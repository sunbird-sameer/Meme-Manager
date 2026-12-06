import os
import time
import threading
import queue
import hashlib
from flask import Flask, render_template, request, jsonify, Response, session, redirect, url_for
from flask_sqlalchemy import SQLAlchemy
from werkzeug.utils import secure_filename
from werkzeug.security import generate_password_hash, check_password_hash

app = Flask(__name__)
app.config['SECRET_KEY'] = 'your-super-secret-key-change-this'
app.config['UPLOAD_FOLDER'] = os.path.join(app.root_path, 'static', 'uploads')
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///memes.db'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

db = SQLAlchemy(app)

# Lazy load EasyOCR
reader = None
def get_ocr_reader():
    global reader
    if reader is None:
        import easyocr
        reader = easyocr.Reader(['en'], gpu=False)
    return reader

# --- Database Models ---
class Settings(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(50), unique=True, nullable=False)
    value = db.Column(db.String(200), nullable=False)

class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password_hash = db.Column(db.String(200), nullable=True)
    is_admin = db.Column(db.Boolean, default=False)

class Meme(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, nullable=True)
    filename = db.Column(db.String(255), nullable=False)
    tags = db.Column(db.Text, default='')
    ocr_text = db.Column(db.Text, default='')
    is_indexed = db.Column(db.Boolean, default=False)
    file_hash = db.Column(db.String(64), nullable=True)

with app.app_context():
    db.create_all()
    os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
    
    try:
        with db.engine.connect() as conn:
            conn.execute(db.text("ALTER TABLE user ADD COLUMN is_admin BOOLEAN DEFAULT 0"))
            conn.commit()
    except Exception:
        pass

    try:
        with db.engine.connect() as conn:
            conn.execute(db.text("ALTER TABLE meme ADD COLUMN file_hash VARCHAR(64)"))
            conn.commit()
    except Exception:
        pass

    if not Settings.query.filter_by(key='multi_user_enabled').first():
        db.session.add(Settings(key='multi_user_enabled', value='false'))
        db.session.commit()
        
    if not Settings.query.filter_by(key='login_mode').first():
        db.session.add(Settings(key='login_mode', value='avatar'))
        db.session.commit()

def compute_file_hash(fpath):
    hasher = hashlib.md5()
    with open(fpath, 'rb') as f:
        while chunk := f.read(8192):
            hasher.update(chunk)
    return hasher.hexdigest()

# Backfill hashes for existing memes if missing
with app.app_context():
    memes_no_hash = Meme.query.filter((Meme.file_hash == None) | (Meme.file_hash == '')).all()
    for m in memes_no_hash:
        folder = app.config['UPLOAD_FOLDER']
        if m.user_id:
            user = User.query.get(m.user_id)
            if user:
                folder = os.path.join(app.config['UPLOAD_FOLDER'], user.username)
        fpath = os.path.join(folder, m.filename)
        if os.path.exists(fpath):
            m.file_hash = compute_file_hash(fpath)
    db.session.commit()

# --- Background Worker & Job Queue ---
job_queue = queue.Queue()
current_job_status = {"active": False, "title": "", "total": 0, "current": 0, "status_text": "Idle"}

def get_user_upload_dir(user_id=None):
    if user_id:
        user = User.query.get(user_id)
        if user:
            ud = os.path.join(app.config['UPLOAD_FOLDER'], user.username)
            os.makedirs(ud, exist_ok=True)
            return ud
    return app.config['UPLOAD_FOLDER']

def run_ocr_on_meme(meme_id):
    with app.app_context():
        meme = Meme.query.get(meme_id)
        if not meme:
            return
        folder = get_user_upload_dir(meme.user_id)
        fpath = os.path.join(folder, meme.filename)
        extracted = ""
        if os.path.exists(fpath):
            try:
                ocr = get_ocr_reader()
                results = ocr.readtext(fpath, detail=0)
                extracted = " ".join(results).strip()
            except Exception as e:
                print(f"OCR error: {e}")

        meme.ocr_text = extracted
        meme.is_indexed = True
        db.session.commit()

def background_worker():
    global current_job_status
    while True:
        job = job_queue.get()
        if job is None:
            break
        
        job_type = job.get('type')
        current_job_status["active"] = True
        current_job_status["current"] = 0

        if job_type == 'index_unindexed':
            current_job_status["title"] = "Indexing Unindexed Memes"
            with app.app_context():
                unindexed = Meme.query.filter_by(is_indexed=False).all()
                current_job_status["total"] = len(unindexed)
                for idx, m in enumerate(unindexed):
                    current_job_status["status_text"] = f"Scanning: {m.filename}"
                    current_job_status["current"] = idx + 1
                    db.session.close()
                    run_ocr_on_meme(m.id)

        elif job_type == 'deduplicate':
            current_job_status["title"] = "De-duplicating Memes"
            with app.app_context():
                all_memes = Meme.query.all()
                current_job_status["total"] = len(all_memes)
                hash_map = {}
                duplicates_removed = 0
                for idx, m in enumerate(all_memes):
                    current_job_status["status_text"] = f"Checking: {m.filename}"
                    current_job_status["current"] = idx + 1
                    if not m.file_hash:
                        folder = get_user_upload_dir(m.user_id)
                        fpath = os.path.join(folder, m.filename)
                        if os.path.exists(fpath):
                            m.file_hash = compute_file_hash(fpath)
                            db.session.commit()
                    
                    if m.file_hash:
                        if m.file_hash in hash_map:
                            target_dir = get_user_upload_dir(m.user_id)
                            fpath = os.path.join(target_dir, m.filename)
                            if os.path.exists(fpath):
                                try:
                                    os.remove(fpath)
                                except Exception:
                                    pass
                            db.session.delete(m)
                            duplicates_removed += 1
                        else:
                            hash_map[m.file_hash] = m.id
                db.session.commit()
                current_job_status["status_text"] = f"Completed! Removed {duplicates_removed} duplicate(s)."

        current_job_status["status_text"] = "Completed!"
        time.sleep(1)
        current_job_status["active"] = False
        job_queue.task_done()

threading.Thread(target=background_worker, daemon=True).start()

# --- Routes ---

@app.route('/')
def index():
    return render_template('index.html')

@app.route('/api/auth/status')
def auth_status():
    mu_setting = Settings.query.filter_by(key='multi_user_enabled').first()
    lm_setting = Settings.query.filter_by(key='login_mode').first()
    multi_user = mu_setting and mu_setting.value == 'true'
    login_mode = lm_setting.value if lm_setting else 'avatar'
    
    user_count = User.query.count()
    needs_setup = multi_user and (user_count == 0)

    current_user_id = session.get('user_id')
    current_user = User.query.get(current_user_id) if current_user_id else None
    
    users = []
    if multi_user and not needs_setup:
        users = [{"id": u.id, "username": u.username, "has_password": bool(u.password_hash), "is_admin": u.is_admin} for u in User.query.all()]

    return jsonify({
        "multi_user": multi_user,
        "login_mode": login_mode,
        "needs_setup": needs_setup,
        "logged_in": bool(current_user) if (multi_user and not needs_setup) else True,
        "current_user": {"id": current_user.id, "username": current_user.username, "is_admin": current_user.is_admin} if current_user else None,
        "users": users
    })

@app.route('/api/users/login', methods=['POST'])
def login_user():
    data = request.json or {}
    username = data.get('username', '').strip()
    user_id = data.get('user_id')
    password = data.get('password', '').strip()
    
    if username:
        user = User.query.filter_by(username=username).first()
    elif user_id:
        user = User.query.get(user_id)
    else:
        return jsonify({"success": False, "error": "User not specified"}), 400

    if not user:
        return jsonify({"success": False, "error": "User not found"}), 404
        
    if user.password_hash:
        if not password or not check_password_hash(user.password_hash, password):
            return jsonify({"success": False, "error": "Incorrect password"}), 401
            
    session['user_id'] = user.id
    return jsonify({"success": True})

@app.route('/api/users/logout', methods=['POST'])
def logout_user():
    session.pop('user_id', None)
    return jsonify({"success": True})

@app.route('/api/users/add', methods=['POST'])
def add_user():
    user_count = User.query.count()
    mu_setting = Settings.query.filter_by(key='multi_user_enabled').first()
    multi_user = mu_setting and mu_setting.value == 'true'

    if user_count > 0 and multi_user:
        current_user_id = session.get('user_id')
        current_user = User.query.get(current_user_id) if current_user_id else None
        admin_count = User.query.filter_by(is_admin=True).count()
        if admin_count > 0 and (not current_user or not current_user.is_admin):
            return jsonify({"success": False, "error": "Admin privileges required"}), 403

    data = request.json or {}
    username = data.get('username', '').strip()
    password = data.get('password', '').strip()
    is_admin = data.get('is_admin', False)

    if not username:
        return jsonify({"success": False, "error": "Username is required"}), 400
    if User.query.filter_by(username=username).first():
        return jsonify({"success": False, "error": "Username already exists"}), 400

    pwd_hash = generate_password_hash(password) if password else None
    
    if user_count == 0 or User.query.filter_by(is_admin=True).count() == 0:
        is_admin = True

    new_user = User(username=username, password_hash=pwd_hash, is_admin=is_admin)
    db.session.add(new_user)
    db.session.commit()
    
    if not session.get('user_id'):
        session['user_id'] = new_user.id

    return jsonify({"success": True})

@app.route('/api/user/update', methods=['POST'])
def update_user_profile():
    current_user_id = session.get('user_id')
    if not current_user_id:
        return jsonify({"success": False, "error": "Not logged in"}), 401
        
    user = User.query.get(current_user_id)
    if not user:
        return jsonify({"success": False, "error": "User not found"}), 404

    data = request.json or {}
    new_username = data.get('username', '').strip()
    new_password = data.get('password', '').strip()

    if not new_username:
        return jsonify({"success": False, "error": "Username cannot be empty"}), 400

    existing = User.query.filter_by(username=new_username).first()
    if existing and existing.id != user.id:
        return jsonify({"success": False, "error": "Username already taken"}), 400

    user.username = new_username
    if new_password:
        user.password_hash = generate_password_hash(new_password)
    
    db.session.commit()
    return jsonify({"success": True})

@app.route('/api/state')
def api_state():
    mu_setting = Settings.query.filter_by(key='multi_user_enabled').first()
    multi_user = mu_setting and mu_setting.value == 'true'
    user_count = User.query.count()

    if multi_user and user_count == 0:
        return jsonify({"memes": [], "all_tags": [], "needs_setup": True})

    current_user_id = session.get('user_id')
    if multi_user and not current_user_id:
        return jsonify({"memes": [], "all_tags": [], "requires_login": True})

    search_q = request.args.get('q', '').strip()
    selected_tag = request.args.get('tag', '').strip()

    query = Meme.query
    if multi_user and current_user_id:
        query = query.filter_by(user_id=current_user_id)

    if search_q:
        terms = search_q.split()
        for term in terms:
            pat = f"%{term}%"
            query = query.filter(
                (Meme.ocr_text.ilike(pat)) | 
                (Meme.tags.ilike(pat)) | 
                (Meme.filename.ilike(pat))
            )

    if selected_tag:
        query = query.filter(Meme.tags.ilike(f"%{selected_tag}%"))

    memes = query.order_by(Meme.id.desc()).all()

    all_tags = set()
    tag_query = Meme.query
    if multi_user and current_user_id:
        tag_query = tag_query.filter_by(user_id=current_user_id)
        
    for m in tag_query.all():
        if m.tags:
            for t in m.tags.split(','):
                if t.strip():
                    all_tags.add(t.strip())

    return jsonify({
        "requires_login": False,
        "memes": [{
            "id": m.id,
            "filename": m.filename,
            "tags": [t.strip() for t in m.tags.split(',') if t.strip()],
            "ocr_text": m.ocr_text,
            "is_indexed": m.is_indexed
        } for m in memes],
        "all_tags": sorted(list(all_tags))
    })

@app.route('/api/upload', methods=['POST'])
def api_upload():
    files = request.files.getlist('files')
    paths = request.form.getlist('paths')
    tags_input = request.form.get('tags', '').strip()
    
    mu_setting = Settings.query.filter_by(key='multi_user_enabled').first()
    multi_user = mu_setting and mu_setting.value == 'true'
    current_user_id = session.get('user_id') if multi_user else None
    
    if multi_user and not current_user_id:
        return jsonify({"success": False, "error": "Unauthorized"}), 401

    target_dir = get_user_upload_dir(current_user_id)
    imported = 0

    for idx, file in enumerate(files):
        if not file or file.filename == '':
            continue
            
        rel_path = paths[idx] if idx < len(paths) else file.filename
        path_parts = rel_path.split('/')
        folder_tags = [p.strip() for p in path_parts[:-1] if p.strip()] if len(path_parts) > 1 else []

        filename = secure_filename(file.filename)
        dest_path = os.path.join(target_dir, filename)

        base, ext = os.path.splitext(filename)
        counter = 1
        while os.path.exists(dest_path):
            filename = f"{base}_{counter}{ext}"
            dest_path = os.path.join(target_dir, filename)
            counter += 1

        file.save(dest_path)
        f_hash = compute_file_hash(dest_path)

        combined_tags = set(folder_tags)
        if tags_input:
            for t in tags_input.split(','):
                if t.strip():
                    combined_tags.add(t.strip())

        new_meme = Meme(
            user_id=current_user_id,
            filename=filename,
            tags=", ".join(combined_tags),
            ocr_text="",
            is_indexed=False,
            file_hash=f_hash
        )
        db.session.add(new_meme)
        db.session.commit()
        imported += 1

    return jsonify({"success": True, "imported": imported})

@app.route('/api/update_tags/<int:meme_id>', methods=['POST'])
def update_tags(meme_id):
    meme = Meme.query.get_or_404(meme_id)
    mu_setting = Settings.query.filter_by(key='multi_user_enabled').first()
    multi_user = mu_setting and mu_setting.value == 'true'
    current_user_id = session.get('user_id') if multi_user else None
    
    if multi_user and meme.user_id != current_user_id:
        return jsonify({"success": False, "error": "Unauthorized"}), 403

    data = request.json or {}
    meme.tags = data.get('tags', '').strip()
    db.session.commit()
    return jsonify({"success": True})

@app.route('/api/bulk/tags', methods=['POST'])
def bulk_edit_tags():
    mu_setting = Settings.query.filter_by(key='multi_user_enabled').first()
    multi_user = mu_setting and mu_setting.value == 'true'
    current_user_id = session.get('user_id')
    current_user = User.query.get(current_user_id) if current_user_id else None

    if multi_user and (not current_user or not current_user.is_admin):
        return jsonify({"success": False, "error": "Admin privileges required"}), 403

    data = request.json or {}
    action = data.get('action')
    target_tag = data.get('tag', '').strip()

    if not target_tag:
        return jsonify({"success": False, "error": "Tag required"}), 400

    query = Meme.query
    if multi_user:
        query = query.filter_by(user_id=current_user.id)
    
    memes = query.all()
    for m in memes:
        existing = [t.strip() for t in m.tags.split(',') if t.strip()]
        if action == 'replace':
            m.tags = target_tag
        elif action == 'add' and target_tag not in existing:
            existing.append(target_tag)
            m.tags = ", ".join(existing)
    db.session.commit()
    return jsonify({"success": True, "count": len(memes)})

@app.route('/api/settings', methods=['GET', 'POST'])
def handle_settings():
    mu_setting = Settings.query.filter_by(key='multi_user_enabled').first()
    lm_setting = Settings.query.filter_by(key='login_mode').first()
    multi_user = mu_setting and mu_setting.value == 'true'
    login_mode = lm_setting.value if lm_setting else 'avatar'
    
    current_user_id = session.get('user_id')
    current_user = User.query.get(current_user_id) if current_user_id else None

    if request.method == 'POST':
        if multi_user and User.query.count() > 0:
            if not current_user or not current_user.is_admin:
                return jsonify({"success": False, "error": "Admin privileges required"}), 403

        data = request.json or {}
        if 'multi_user_enabled' in data:
            new_mu = data.get('multi_user_enabled', False)
            if new_mu and User.query.count() == 0:
                default_admin = User(username='admin', password_hash=None, is_admin=True)
                db.session.add(default_admin)
                db.session.commit()
                session['user_id'] = default_admin.id
            mu_setting.value = 'true' if new_mu else 'false'

        if 'login_mode' in data:
            lm_setting.value = data.get('login_mode')

        db.session.commit()
        return jsonify({"success": True})
        
    return jsonify({
        "multi_user_enabled": multi_user,
        "login_mode": login_mode,
        "is_admin": current_user.is_admin if current_user else (User.query.count() == 0),
        "current_user": {"id": current_user.id, "username": current_user.username} if current_user else None,
        "users": [{"id": u.id, "username": u.username, "is_admin": u.is_admin} for u in User.query.all()]
    })

@app.route('/api/jobs/start_index', methods=['POST'])
def start_indexing():
    mu_setting = Settings.query.filter_by(key='multi_user_enabled').first()
    multi_user = mu_setting and mu_setting.value == 'true'
    current_user_id = session.get('user_id')
    current_user = User.query.get(current_user_id) if current_user_id else None

    if multi_user and User.query.count() > 0:
        if not current_user or not current_user.is_admin:
            return jsonify({"success": False, "error": "Admin privileges required"}), 403

    job_queue.put({'type': 'index_unindexed'})
    return jsonify({"success": True, "message": "Indexing started."})

@app.route('/api/jobs/start_dedup', methods=['POST'])
def start_deduplication():
    mu_setting = Settings.query.filter_by(key='multi_user_enabled').first()
    multi_user = mu_setting and mu_setting.value == 'true'
    current_user_id = session.get('user_id')
    current_user = User.query.get(current_user_id) if current_user_id else None

    if multi_user and User.query.count() > 0:
        if not current_user or not current_user.is_admin:
            return jsonify({"success": False, "error": "Admin privileges required"}), 403

    job_queue.put({'type': 'deduplicate'})
    return jsonify({"success": True, "message": "De-duplication started."})

@app.route('/api/jobs/stream')
def job_stream():
    def event_stream():
        import json
        while True:
            yield f"data: {json.dumps(current_job_status)}\n\n"
            time.sleep(0.5)
    return Response(event_stream(), mimetype="text/event-stream")

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=8484, debug=False)
