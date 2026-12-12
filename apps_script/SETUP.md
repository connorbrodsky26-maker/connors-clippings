# Google Apps Script Uploader Setup

Follow these steps once to set up the shared Google Drive upload broker for **Connor's Clippings**:

1. **Create a throwaway Gmail account**
   - Create a dedicated Google account (e.g., `connors.clippings.storage@gmail.com`) so your personal Drive storage and account stay separate.

2. **Create and share the Drive folder**
   - Sign in to [Google Drive](https://drive.google.com/) with that account and create a new folder (e.g., `Connors Clippings`).
   - Right-click the folder → **Share** → **General access** → change to **Anyone with the link** (role: **Viewer**).
   - Open the folder and copy its **Folder ID** from the browser URL:
     `https://drive.google.com/drive/folders/<FOLDER_ID>`

3. **Create the Apps Script project and enable the manifest**
   - Go to [script.google.com](https://script.google.com/) while signed into the same throwaway account and click **New project**.
   - Click the **Project Settings** (gear icon) on the left and check **Show "appsscript.json" manifest file in editor**.

4. **Paste `Code.gs` and `appsscript.json`**
   - In the **Editor**, replace the contents of `Code.gs` with `apps_script/Code.gs`.
   - Open `appsscript.json` and replace its contents with `apps_script/appsscript.json`.
   - Save both files (`Ctrl+S`).

5. **Set Script Properties**
   - Go back to **Project Settings** → **Script Properties** → **Add script property**.
   - Add both properties:
     - `UPLOAD_SECRET`: a strong random password you choose (shared with your desktop client config).
     - `FOLDER_ID`: the Google Drive folder ID copied in Step 2.

6. **Deploy as a Web App**
   - Click **Deploy** → **New deployment**.
   - Click the gear icon next to **Select type** and choose **Web app**.
   - Set **Execute as** to **Me** (`your throwaway account`).
   - Set **Who has access** to **Anyone**.
   - Click **Deploy**, click **Authorize access**, choose your throwaway account, and approve the Drive and external request permissions (if Google shows an "unverified app" warning, click **Advanced** → **Go to <project> (unsafe)** → **Allow**).

7. **Copy and test the Web App URL**
   - Copy the **Web app URL** (`https://script.google.com/macros/s/.../exec`).
   - Open it directly in your browser. You should see:
     ```json
     {"ok":true,"service":"connors-clippings-uploader"}
     ```

8. **Notes for later**
   - Whenever you edit `Code.gs`, you must create a **New deployment** (or **Manage deployments** → edit → **New version**) for changes to go live.
   - Google Apps Script returns an HTTP `302` redirect on `POST` responses; clients must have redirect-following enabled when posting to the Web App URL.
