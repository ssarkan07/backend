from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Header, Depends, Request
from fastapi.responses import RedirectResponse
from typing import List, Optional
import shutil
import os
import io
import httpx
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload
import img2pdf
from PIL import Image
from dotenv import load_dotenv

# Load .env out of frontend directory
dotenv_path = os.path.join(os.path.dirname(__file__), '..', 'frontend', '.env')
load_dotenv(dotenv_path)

app = FastAPI()

# --- OAuth2 Configuration ---
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "YOUR_GOOGLE_CLIENT_ID")
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "YOUR_GOOGLE_CLIENT_SECRET")
GOOGLE_REDIRECT_URI = os.environ.get("GOOGLE_REDIRECT_URI", "http://127.0.0.1:8000/auth/callback")



def get_drive_service(authorization: str = Header(...)):
    """
    Extracts the Bearer token from the Authorization header and builds the Drive service.
    """
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Invalid Authorization header")
    
    token = authorization.split(" ")[1]
    creds = Credentials(token=token)
    try:
        service = build('drive', 'v3', credentials=creds)
        return service
    except Exception as e:
        raise HTTPException(status_code=401, detail=f"Authentication failed: {str(e)}")

def check_or_create_root_folder(service, folder_name="My Doc"):
    """
    Checks if 'My Doc' folder exists. If not, creates it.
    Then ensures default subfolders ["Bills", "Notes", "Certificates", "Receipts"] exist.
    Returns the root folder ID.
    """
    try:
        # 1. Check/Create Root "My Doc"
        print("Backend DEBUG: Listing root folder...")
        query = f"mimeType = 'application/vnd.google-apps.folder' and name = '{folder_name}' and trashed = false"
        results = service.files().list(q=query, fields="files(id, name)").execute()
        print("Backend DEBUG: Root folder list result received.")
        files = results.get('files', [])

        if files:
            root_id = files[0]['id']
        else:
            file_metadata = {
                'name': folder_name,
                'mimeType': 'application/vnd.google-apps.folder'
            }
            folder = service.files().create(body=file_metadata, fields='id').execute()
            root_id = folder['id']

        # 2. Check/Create Default Subfolders
        default_folders = ["Bills", "Notes", "Certificates", "Receipts", "Documents"]
        for sub in default_folders:
            print(f"Backend DEBUG: Checking subfolder: {sub}")
            query = f"mimeType = 'application/vnd.google-apps.folder' and name = '{sub}' and '{root_id}' in parents and trashed = false"
            results = service.files().list(q=query, fields="files(id)").execute()
            print(f"Backend DEBUG: Subfolder {sub} results received.")
            if not results.get('files'):
                # Create subfolder
                print(f"Creating default folder: {sub}")
                file_metadata = {
                    'name': sub,
                    'parents': [root_id],
                    'mimeType': 'application/vnd.google-apps.folder'
                }
                service.files().create(body=file_metadata, fields='id').execute()
        
        return root_id

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error checking/creating root folder: {str(e)}")

@app.get("/")
def read_root():
    return {"message": "Google Drive Upload Backend Running"}

import urllib.parse
from fastapi.responses import RedirectResponse

@app.get("/auth/login")
def login_google():
    """Redirects the user to Google's OAuth 2.0 consent screen."""
    scope = "openid email profile https://www.googleapis.com/auth/drive.file"
    params = {
        "client_id": GOOGLE_CLIENT_ID,
        "redirect_uri": GOOGLE_REDIRECT_URI,
        "response_type": "code",
        "scope": scope,
        "access_type": "offline",
        "prompt": "consent"
    }
    
    query_string = urllib.parse.urlencode(params)
    auth_url = f"https://accounts.google.com/o/oauth2/v2/auth?{query_string}"
    
    return RedirectResponse(auth_url)

@app.get("/auth/callback")
async def auth_callback(code: str):
    """Handles the redirect from Google securely, extracting the token to redirect to the app."""
    token_url = "https://oauth2.googleapis.com/token"
    payload = {
        "code": code,
        "client_id": GOOGLE_CLIENT_ID,
        "client_secret": GOOGLE_CLIENT_SECRET,
        "redirect_uri": GOOGLE_REDIRECT_URI,
        "grant_type": "authorization_code"
    }
    
    async with httpx.AsyncClient() as client:
        response = await client.post(token_url, data=payload)
        token_data = response.json()
        
    if "error" in token_data:
        raise HTTPException(status_code=400, detail=token_data.get("error_description", "Unknown Error"))
        
    access_token = token_data.get("access_token")
    refresh_token = token_data.get("refresh_token", "")
    id_token = token_data.get("id_token", "")
    
    # Redirect back to the Flutter app via custom scheme
    flutter_redirect_url = f"mydoc://auth?access_token={access_token}&refresh_token={refresh_token}&id_token={id_token}"
    return RedirectResponse(url=flutter_redirect_url)

@app.post("/upload")
async def upload_file(
    files: List[UploadFile] = File(...),
    folder_name: str = Form(...), # intended subfolder name
    folder_id: Optional[str] = Form(None), 
    custom_name: Optional[str] = Form(None),
    service = Depends(get_drive_service)
):
    try:
        print(f"--- BACKEND: Upload request received for folder: {folder_name} (custom_name: {custom_name}) ---")
        # 1. Get Root Folder "My Doc"
        root_id = check_or_create_root_folder(service)
        
        # 2. Determine target parent folder
        target_parent_id = root_id
        if folder_name and folder_name.lower() != "my doc":
            # Normalize to Title Case (e.g., "receipts" -> "Receipts")
            normalized_name = folder_name.strip().title()
            if normalized_name == "Document":
                normalized_name = "Documents"
            
            # Search for folder_name inside root_id
            query = f"mimeType = 'application/vnd.google-apps.folder' and name = '{normalized_name}' and '{root_id}' in parents and trashed = false"
            results = service.files().list(q=query, fields="files(id, name)").execute()
            folders = results.get('files', [])
            
            if folders:
                 target_parent_id = folders[0]['id']
            else:
                # Create subfolder inside My Doc if it doesn't exist
                print(f"Creating missing subfolder: {normalized_name}")
                file_metadata = {
                    'name': normalized_name,
                    'parents': [root_id],
                    'mimeType': 'application/vnd.google-apps.folder'
                }
                subfolder = service.files().create(body=file_metadata, fields='id').execute()
                target_parent_id = subfolder['id']
            
            print(f"--- BACKEND: Target parent ID determined: {target_parent_id} (Folder: {folder_name}) ---")
            folder_name = normalized_name # Update for return value

        uploaded_files_info = []

        # 3. Check if we should convert to PDF
        def is_image(file: UploadFile):
             if file.content_type.startswith('image/'):
                 return True
             ext = os.path.splitext(file.filename)[1].lower()
             return ext in ['.jpg', '.jpeg', '.png', '.bmp', '.gif', '.tiff', '.webp']

        is_all_images = len(files) > 0 and all(is_image(f) for f in files)
        
        if is_all_images:
            print("Detected images (count: {}), converting to PDF...".format(len(files)))
            image_bytes_list = []
            
            # Determine PDF name
            if custom_name:
                pdf_name = f"{custom_name}.pdf"
            else:
                pdf_name = f"{os.path.splitext(files[0].filename)[0]}_merged.pdf"

            for file in files:
                await file.seek(0)
                content = await file.read()
                image_bytes_list.append(content)
            
            pdf_bytes = img2pdf.convert(image_bytes_list)
            media = MediaIoBaseUpload(io.BytesIO(pdf_bytes), mimetype='application/pdf', resumable=True)
            file_metadata = {'name': pdf_name, 'parents': [target_parent_id]}
            
            uploaded_file = service.files().create(
                body=file_metadata, 
                media_body=media, 
                fields='id, name, mimeType, webViewLink, thumbnailLink'
            ).execute()
            
            uploaded_files_info.append({
                "id": uploaded_file.get('id'),
                "name": uploaded_file.get('name'),
                "type": "file",
                "webViewLink": uploaded_file.get('webViewLink'),
                "thumbnailLink": uploaded_file.get('thumbnailLink')
            })
            
        else:
            # Upload individually
            for i, file in enumerate(files):
                await file.seek(0)
                file_content = await file.read()
                media = MediaIoBaseUpload(io.BytesIO(file_content), mimetype=file.content_type, resumable=True)
                
                # Determine individual name
                if custom_name:
                    ext = os.path.splitext(file.filename)[1]
                    name_part = f"{custom_name}_{i+1}" if len(files) > 1 else custom_name
                    file_name = f"{name_part}{ext}"
                else:
                    file_name = file.filename

                file_metadata = {'name': file_name, 'parents': [target_parent_id]}
                
                uploaded_file = service.files().create(
                    body=file_metadata, 
                    media_body=media, 
                    fields='id, name, mimeType, webViewLink, thumbnailLink'
                ).execute()
                
                f_type = "folder" if uploaded_file.get('mimeType') == 'application/vnd.google-apps.folder' else "file"
                uploaded_files_info.append({
                    "id": uploaded_file.get('id'),
                    "name": uploaded_file.get('name'),
                    "type": f_type,
                    "webViewLink": uploaded_file.get('webViewLink'),
                    "thumbnailLink": uploaded_file.get('thumbnailLink')
                })

        return {
            "status": "success", 
            "uploaded": uploaded_files_info,
            "target_folder": folder_name
        }
    except Exception as e:
        print(f"Error in upload: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/create_folder")
def create_folder(
    folder_name: str = Form(...), 
    parent_folder: Optional[str] = Form("My Doc"),
    service = Depends(get_drive_service)
):
    try:
        # Ensure Root Exists
        root_id = check_or_create_root_folder(service)
        
        parent_id = root_id
        if parent_folder and parent_folder != "My Doc":
             query = f"mimeType = 'application/vnd.google-apps.folder' and name = '{parent_folder}' and '{root_id}' in parents and trashed = false"
             results = service.files().list(q=query, fields="files(id, name)").execute()
             folders = results.get('files', [])
             if folders:
                 parent_id = folders[0]['id']
             else:
                 file_metadata = {'name': parent_folder, 'parents': [root_id], 'mimeType': 'application/vnd.google-apps.folder'}
                 p_folder = service.files().create(body=file_metadata, fields='id').execute()
                 parent_id = p_folder['id']

        file_metadata = {
            'name': folder_name,
            'parents': [parent_id],
            'mimeType': 'application/vnd.google-apps.folder'
        }
        folder = service.files().create(body=file_metadata, fields='id, name, webViewLink').execute()
        
        return {
            "status": "success",
            "folder": {
                "id": folder.get('id'),
                "name": folder.get('name'),
                "type": "folder",
                "webViewLink": folder.get('webViewLink'),
                "thumbnailLink": None
            }
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/files")
def list_files(
    folder_name: Optional[str] = "My Doc",
    search_query: Optional[str] = None,
    service = Depends(get_drive_service)
):
    try:
        root_id = check_or_create_root_folder(service)
        
        target_id = root_id
        if folder_name != "My Doc" and not search_query:
             query = f"mimeType = 'application/vnd.google-apps.folder' and name = '{folder_name}' and '{root_id}' in parents and trashed = false"
             results = service.files().list(q=query, fields="files(id, name)").execute()
             folders = results.get('files', [])
             if folders:
                 target_id = folders[0]['id']
             else:
                 return {"files": []} 
        
        if search_query:
            # Global search ignoring target_id bounds
            query = f"name contains '{search_query}' and trashed = false"
        else:
            query = f"'{target_id}' in parents and trashed = false"
            
        results = service.files().list(q=query, fields="files(id, name, mimeType, webViewLink, thumbnailLink)").execute()
        files = results.get('files', [])
        
        formatted_files = []
        for f in files:
            f_type = "folder" if f['mimeType'] == 'application/vnd.google-apps.folder' else "file"
            formatted_files.append({
                "id": f['id'], 
                "name": f['name'], 
                "type": f_type,
                "webViewLink": f.get('webViewLink'),
                "thumbnailLink": f.get('thumbnailLink')
            })
            
        return {"files": formatted_files}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/recent")
def get_recent_files(
    days: int = 7,
    search_query: Optional[str] = None,
    service = Depends(get_drive_service)
):
    try:
        from datetime import datetime, timedelta, timezone
        time_threshold = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        
        # We need to return files created recently. We only care about files, not folders.
        query = f"mimeType != 'application/vnd.google-apps.folder' and createdTime >= '{time_threshold}' and trashed = false"
        if search_query:
            query += f" and name contains '{search_query}'"
            
        results = service.files().list(q=query, orderBy="createdTime desc", fields="files(id, name, mimeType, webViewLink, thumbnailLink, createdTime, parents)").execute()
        files = results.get('files', [])
        
        parent_cache = {}
        formatted_files = []
        for f in files:
            parent_id = f.get('parents', [''])[0] if f.get('parents') else None
            folder_name = "Unknown"
            if parent_id:
                if parent_id in parent_cache:
                    folder_name = parent_cache[parent_id]
                else:
                    try:
                        folder_meta = service.files().get(fileId=parent_id, fields="name").execute()
                        folder_name = folder_meta.get('name', 'Unknown')
                        parent_cache[parent_id] = folder_name
                    except:
                        pass
            
            formatted_files.append({
                "id": f['id'],
                "name": f['name'],
                "type": "file",
                "webViewLink": f.get('webViewLink'),
                "thumbnailLink": f.get('thumbnailLink'),
                "createdTime": f.get('createdTime'),
                "folderName": folder_name
            })
            
        return {"files": formatted_files}
    except Exception as e:
        print(f"Error fetching recent files: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.delete("/delete/{file_id}")
def delete_file(file_id: str, service = Depends(get_drive_service)):
    try:
        service.files().delete(fileId=file_id).execute()
        return {
            "status": "success",
            "deleted_id": file_id,
            "message": "File deleted successfully"
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.put("/rename/{file_id}")
def rename_file(
    file_id: str, 
    new_name: str = Form(...),
    service = Depends(get_drive_service)
):
    try:
        file_metadata = {'name': new_name}
        updated_file = service.files().update(
            fileId=file_id, 
            body=file_metadata,
            fields='id, name, mimeType, webViewLink, thumbnailLink'
        ).execute()
        
        return {
            "status": "success",
            "id": updated_file.get('id'),
            "name": updated_file.get('name')
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
