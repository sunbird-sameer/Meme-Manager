# Meme Explorer

Meme Explorer is a small, self-hosted web app for collecting and organizing meme images. Browse your collection in a responsive gallery, search by filename or tags, and optionally use OCR to search text found in images.

## Features

- Upload multiple images or import an entire folder.
- Add tags during upload or edit them later; folder names are imported as tags.
- Search by filename, tags, and text recognized in images.
- Run OCR indexing and duplicate-file cleanup from the Jobs settings.
- Optionally enable multiple user profiles with avatar or username/password login.

## Requirements

- Python 3.10 or newer
- pip
- EasyOCR's PyTorch dependencies (installed with EasyOCR; CPU mode is used by default)

## Setup

```bash
git clone <repository-url>
cd <repository-directory>
python -m venv .venv
```

Activate the environment:

```bash
# macOS / Linux
source .venv/bin/activate

# Windows PowerShell
.venv\Scripts\Activate.ps1
```

Install the Python packages:

```bash
python -m pip install --upgrade pip
pip install -r requirements.txt
```

## Run

```bash
python app.py
```

Open [http://localhost:8484](http://localhost:8484) in your browser. The SQLite database is created automatically on first run. Uploaded images are stored under `static/uploads/`.

The first OCR indexing run downloads EasyOCR's English recognition models and may take some time. OCR is loaded only when indexing is started. The app currently initializes EasyOCR in CPU mode.

## Usage

1. Select **Upload** to choose image files or a folder. Add comma-separated tags if desired.
2. Select a meme to view it, edit its tags, and see extracted OCR text.
3. Search from the top bar or choose a tag from the sidebar.
4. Open **Settings → Jobs** to index images for OCR or remove duplicate files.
5. Enable multi-user profiles in **Settings → General** if you want separate collections and logins.

## Data and configuration

- `memes.db` is the SQLite database, created automatically by Flask-SQLAlchemy.
- `static/uploads/` contains uploaded images. Back up both the database and this folder to preserve your collection.
- Multi-user mode stores each user's uploads in a username-specific subfolder.
- The application listens on `0.0.0.0:8484` by default. Change the `app.run(...)` call at the bottom of `app.py` to use a different host or port.

For a private local collection, keep the server on a trusted network. Before exposing it to the public internet, configure a strong Flask secret key and deploy behind a production WSGI server with appropriate access controls. The built-in Flask development server is intended for local use.

## Dependencies

Python package dependencies are listed in [`requirements.txt`](requirements.txt).
