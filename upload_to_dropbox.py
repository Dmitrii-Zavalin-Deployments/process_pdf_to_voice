import dropbox
import json
import os
import requests
import sys
import time

# Function to refresh the access token
def refresh_access_token(refresh_token, client_id, client_secret):
    url = "https://api.dropbox.com/oauth2/token"
    data = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
        "client_secret": client_secret
    }
    response = requests.post(url, data=data)
    if response.status_code == 200:
        return response.json()["access_token"]
    else:
        raise Exception("Failed to refresh access token")

# Format file sizes into human-readable strings (KB, MB, GB)
def format_size(size_bytes):
    if size_bytes == 0:
        return "0 B"
    units = ["B", "KB", "MB", "GB"]
    i = 0
    while size_bytes >= 1024 and i < len(units) - 1:
        size_bytes /= 1024.0
        i += 1
    return f"{size_bytes:.2f} {units[i]}"

# Function to upload a file to Dropbox with chunking, retry mechanisms, and rich logging
def upload_file_to_dropbox(local_file_path, dropbox_file_path, refresh_token, client_id, client_secret):
    file_name = os.path.basename(local_file_path)
    file_size = os.path.getsize(local_file_path)
    readable_size = format_size(file_size)
    
    print(f"\n📁 Preparing upload: '{file_name}' (Total Size: {readable_size})")

    # Refresh access token and initialize client
    access_token = refresh_access_token(refresh_token, client_id, client_secret)
    dbx = dropbox.Dropbox(access_token)

    # Threshold for chunked uploads (Files > 4MB use chunking sessions, smaller files use direct upload)
    CHUNK_SIZE = 4 * 1024 * 1024  # 4 MB chunks
    max_retries = 3

    attempt = 0
    while attempt < max_retries:
        try:
            with open(local_file_path, "rb") as f:
                if file_size <= CHUNK_SIZE:
                    print(f" -> File size is small ({readable_size}). Performing direct upload...")
                    dbx.files_upload(f.read(), dropbox_file_path, mode=dropbox.files.WriteMode.overwrite)
                    print(f" ✔️ Successfully uploaded '{file_name}' via direct upload to: {dropbox_file_path}")
                else:
                    # Chunked session for larger files
                    num_chunks = (file_size + CHUNK_SIZE - 1) // CHUNK_SIZE
                    print(f" -> Large file detected. Splitting into {num_chunks} chunk(s) of up to {format_size(CHUNK_SIZE)} each.")
                    
                    # 1. Start upload session
                    chunk_data = f.read(CHUNK_SIZE)
                    print(f"   [Chunk 1/{num_chunks}] Uploading session start ({format_size(len(chunk_data))})...")
                    start_result = dbx.files_upload_session_start(chunk_data)
                    cursor = dropbox.files.UploadSessionCursor(
                        session_id=start_result.session_id,
                        offset=f.tell()
                    )
                    commit = dropbox.files.CommitInfo(path=dropbox_file_path, mode=dropbox.files.WriteMode.overwrite)

                    # 2. Append intermediate chunks
                    chunk_index = 2
                    while f.tell() < file_size:
                        chunk_data = f.read(CHUNK_SIZE)
                        remaining = file_size - f.tell()
                        
                        # Check if this is the final chunk
                        if f.tell() >= file_size or len(chunk_data) == file_size: # safety condition handled by loop
                            pass

                        if f.tell() == file_size:
                            # Finished right on boundary
                            break
                        
                        if remaining <= CHUNK_SIZE:
                            # Last chunk will be finalized in upload_session_finish
                            break

                        print(f"   [Chunk {chunk_index}/{num_chunks}] Uploading append chunk ({format_size(len(chunk_data))}) at offset {format_size(cursor.offset)}...")
                        dbx.files_upload_session_append_v2(chunk_data, cursor)
                        cursor.offset = f.tell()
                        chunk_index += 1

                    # 3. Finalize upload session with the last chunk
                    final_chunk = f.read() # Read remaining bytes
                    print(f"   [Chunk Final/{num_chunks}] Committing and finalizing session ({format_size(len(final_chunk))})...")
                    dbx.files_upload_session_finish(final_chunk, cursor, commit)
                    print(f" ✔️ Successfully completed chunked upload for '{file_name}' to: {dropbox_file_path}")

            # Break retry loop on success
            break

        except Exception as e:
            attempt += 1
            print(f" ⚠️ Warning: Upload attempt {attempt} of '{file_name}' failed with error: {e}")
            if attempt < max_retries:
                sleep_time = 3 * attempt
                print(f" 🔄 Retrying upload in {sleep_time} seconds...")
                time.sleep(sleep_time)
                # Refresh token fresh for retry in case token expired during long stalled connections
                access_token = refresh_access_token(refresh_token, client_id, client_secret)
                dbx = dropbox.Dropbox(access_token)
            else:
                print(f" ❌ Critical Error: Failed to upload file '{file_name}' after {max_retries} attempts.")
                raise e

# Entry point for the script
if __name__ == "__main__":
    if len(sys.argv) < 4:
        print("Usage: python upload_to_dropbox.py <refresh_token> <client_id> <client_secret>")
        sys.exit(1)

    # Command-line arguments
    audio_directory = "./downloaded_pdfs/audio_output"  # Path containing generated audio files
    refresh_token = sys.argv[1]                         # Dropbox refresh token
    client_id = sys.argv[2]                             # Dropbox client ID
    client_secret = sys.argv[3]                         # Dropbox client secret

    # Read configuration dynamically from config.json (with defaults)
    config_path = "config.json"
    dropbox_folder = "/Exchange/pdf_to_voice"
    target_output_filename = None
    
    if os.path.exists(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                config = json.load(f)
                dropbox_folder = config.get("dropbox_folder", dropbox_folder)
                target_output_filename = config.get("output_filename")
        except Exception as e:
            print(f"Warning: Could not read {config_path} ({e}), using default folder: {dropbox_folder}")

    # Check if the local audio directory exists
    if not os.path.isdir(audio_directory):
        print(f"Directory {audio_directory} does not exist. Please ensure audio has been generated.")
        sys.exit(1)

    uploaded_count = 0
    audio_extensions = (".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac")

    print(f"scanning directory '{audio_directory}' for generated audio files...")

    # Iterate through all audio files in the directory and upload them
    for file_name in os.listdir(audio_directory):
        if file_name.lower().endswith(audio_extensions):
            if target_output_filename and file_name != target_output_filename:
                pass

            local_file_path = os.path.join(audio_directory, file_name)
            dropbox_file_path = f"{dropbox_folder}/{file_name}"

            # Call the upload function for each audio track
            upload_file_to_dropbox(local_file_path, dropbox_file_path, refresh_token, client_id, client_secret)
            uploaded_count += 1

    print("\n" + "="*60)
    if uploaded_count > 0:
        print(f" 🎉 All {uploaded_count} natural speech audio file(s) have been successfully uploaded to Dropbox!")
    else:
        print(" ❌ No supported audio files found to upload.")
    print("="*60)