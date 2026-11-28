# Family Recipes Web App

- A simple, warm, easy-to-read recipe web app built for **Google Cloud Run** and **Google Cloud Storage**, secured with **Identity-Aware Proxy (IAP)** and Google accounts.
- Will cost only pennies per month under most normal usage situations.


## Features

- **Upload recipes in any format or take a photo!:** Photos (`.jpg`, `.png`, `.webp`, `.heic`), PDFs (text or scanned), and Word documents (`.docx`).
- **One recipe per file, or merge multi-page cards:** Upload a batch of files at once (each becomes its own recipe with a live progress dialog), or check **Merge all selected files into one recipe** for front-and-back recipe cards or recipes with multiple pages.
- **Automatic recipe extraction:** Uses Vertex AI Gemini to extract title, category, tags, prep/cook time, servings, ingredients, instructions, and notes for full-text search.
- **Originals preserved:** Every uploaded photo, PDF, or Word document is stored untouched right alongside its recipe.
- **Type or paste with a rich text editor:** Paste recipes from emails, documents, or websites with formatting preserved.
- **Kitchen-friendly UX:** Large readable text, **Sans / Serif / Mono** font switcher, checkable ingredient lists and clean print support.
- **Private & low-cost:** Protected by Google IAP (only approved Google accounts can access it), and Cloud Run scales down to zero when idle.

---

## Easy Deployment (Recommended)

### Prerequisites
1. A Google Cloud project with billing enabled.
2. The [Google Cloud CLI (`gcloud`)](https://cloud.google.com/sdk/docs/install) installed and signed in (`gcloud auth login`).

### Step 1: Set your variables
Open a terminal in this folder and set your project ID, Google account email, region, and app title:

```bash
export PROJECT_ID="your-gcp-project-id"
export USER_EMAIL="you@gmail.com"
export REGION="us-west1"
export APP_TITLE="Family Recipes"
```

### Step 2: Run the deployment script
Run the automated script—it will enable all required Google Cloud APIs, create the storage bucket (`${PROJECT_ID}-recipes`) and service account, deploy to Cloud Run with IAP enabled, and grant your Google account access:

```bash
./deploy.sh
```

Open the **Service URL** printed at the end in your browser and sign in with your Google account.

> **Note for personal GCP projects (no Google Workspace Organization):**
> If `gcloud run deploy` prints a warning about enabling IAP for the first time outside an Organization, open the [Google Cloud Console → Cloud Run](https://console.cloud.google.com/run), click the **recipes** service → **Security** tab, and finish the one-time IAP toggle if prompted.

---

## Manual Deployment (Step-by-Step)

If you prefer to run each Google Cloud command yourself instead of using `deploy.sh`:

### Step 1: Set your variables
```bash
export PROJECT_ID="your-gcp-project-id"
export REGION="us-west1"
export BUCKET_NAME="${PROJECT_ID}-recipes"
export APP_TITLE="Family Recipes"
export USER_EMAIL="you@gmail.com"
```

### Step 2: Enable required Google Cloud APIs

```bash
gcloud services enable \
  run.googleapis.com \
  storage.googleapis.com \
  aiplatform.googleapis.com \
  cloudbuild.googleapis.com \
  artifactregistry.googleapis.com \
  iap.googleapis.com \
  --project="$PROJECT_ID"
```

### Step 3: Create the storage bucket and service account

```bash
# 1. Create a private bucket for recipes and original uploads
gcloud storage buckets create "gs://${BUCKET_NAME}" \
  --project="$PROJECT_ID" \
  --location="$REGION" \
  --uniform-bucket-level-access

# 2. Create a dedicated service account for Cloud Run
gcloud iam service-accounts create recipes-cloud-run \
  --project="$PROJECT_ID" \
  --display-name="Recipes Cloud Run"

# 3. Grant the service account access to the bucket and Vertex AI
gcloud storage buckets add-iam-policy-binding "gs://${BUCKET_NAME}" \
  --member="serviceAccount:recipes-cloud-run@${PROJECT_ID}.iam.gserviceaccount.com" \
  --role="roles/storage.objectAdmin"

gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --member="serviceAccount:recipes-cloud-run@${PROJECT_ID}.iam.gserviceaccount.com" \
  --role="roles/aiplatform.user"
```

### Step 4: Deploy to Cloud Run (with IAP)

```bash
gcloud run deploy recipes \
  --source . \
  --project="$PROJECT_ID" \
  --region="$REGION" \
  --min-instances=0 \
  --max-instances=1 \
  --memory=1Gi \
  --cpu=1 \
  --iap \
  --no-allow-unauthenticated \
  --service-account="recipes-cloud-run@${PROJECT_ID}.iam.gserviceaccount.com" \
  --set-env-vars="GCP_PROJECT=${PROJECT_ID},GCP_LOCATION=global,BUCKET_NAME=${BUCKET_NAME},GEMINI_MODEL=gemini-3.8-flash,APP_TITLE=${APP_TITLE}"
```

### Step 5: Allow your Google account(s) through IAP

Grant IAP access to yourself (and any family members you want to share the recipe box with), change USER_EMAIL to your desired email address:

```bash
gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --member="user:${USER_EMAIL}" \
  --role="roles/iap.httpsResourceAccessor"
```

> **Note for personal GCP projects (no Google Workspace Organization):**
> If `gcloud run deploy` prints a warning about enabling IAP for the first time outside an Organization, open the [Google Cloud Console → Cloud Run](https://console.cloud.google.com/run), click the **recipes** service → **Security** tab, and finish the one-time IAP toggle if prompted.

Open the **Service URL** printed by `gcloud run deploy` in your browser and sign in with your Google account.

---

## Run Locally (Without GCP)

You can run and test the app locally using a local folder instead of Google Cloud Storage:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

export LOCAL_STORAGE_DIR="./local_data"
export APP_TITLE="Family Recipes (Local)"
uvicorn app.main:app --reload --port 8080
```

Then open [http://localhost:8080](http://localhost:8080).

To run the test suite:

```bash
pip install pytest httpx
python -m pytest -v
```

---

## Configuration (Environment Variables)

| Variable | Default | Description |
| --- | --- | --- |
| `GCP_PROJECT` | `""` | Your Google Cloud project ID |
| `BUCKET_NAME` | `""` | Your Cloud Storage bucket name |
| `GCP_LOCATION` | `global` | Vertex AI location for Gemini |
| `GEMINI_MODEL` | `gemini-3.8-flash` | Gemini model used to extract recipes |
| `APP_TITLE` | `Family Recipes` | Header and page title |
| `MAX_UPLOAD_MB` | `50` | Maximum size per uploaded file in MB |
| `LOCAL_STORAGE_DIR` | `""` | If set, stores recipes on local disk instead of GCS |
