#!/usr/bin/env bash
set -euo pipefail

# Easy, idempotent deployment script for Family Recipes on Google Cloud Run.
# Usage:
#   export PROJECT_ID="your-gcp-project-id"
#   export USER_EMAIL="you@gmail.com"
#   ./deploy.sh

if ! command -v gcloud >/dev/null 2>&1; then
  echo "Error: Google Cloud CLI (gcloud) is not installed."
  echo "Install it from: https://cloud.google.com/sdk/docs/install"
  exit 1
fi

if [[ -z "${PROJECT_ID:-}" || "${PROJECT_ID}" == "your-gcp-project-id" ]]; then
  echo "Error: Please set PROJECT_ID to your Google Cloud project ID first:"
  echo '  export PROJECT_ID="my-project-123"'
  exit 1
fi

if [[ -z "${USER_EMAIL:-}" || "${USER_EMAIL}" == "you@gmail.com" ]]; then
  echo "Error: Please set USER_EMAIL to the Google account email you want to allow:"
  echo '  export USER_EMAIL="me@gmail.com"'
  exit 1
fi

ACTIVE_ACCOUNT="$(gcloud auth list --filter=status:ACTIVE --format='value(account)' | head -n 1 || true)"
if [[ -z "${ACTIVE_ACCOUNT}" ]]; then
  echo "You are not signed in to gcloud. Running 'gcloud auth login'..."
  gcloud auth login
fi

REGION="${REGION:-us-west1}"
APP_TITLE="${APP_TITLE:-Family Recipes}"
BUCKET_NAME="${BUCKET_NAME:-${PROJECT_ID}-recipes}"
SERVICE_NAME="${SERVICE_NAME:-recipes}"
SA_NAME="recipes-cloud-run"
SA_EMAIL="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
GEMINI_MODEL="${GEMINI_MODEL:-gemini-3.8-flash}"

echo "==> Deploying '${APP_TITLE}' to project '${PROJECT_ID}' (${REGION})..."

echo "==> 1/5 Enabling required Google Cloud APIs..."
gcloud services enable \
  run.googleapis.com \
  storage.googleapis.com \
  aiplatform.googleapis.com \
  cloudbuild.googleapis.com \
  artifactregistry.googleapis.com \
  iap.googleapis.com \
  --project="$PROJECT_ID" \
  --quiet

echo "==> 2/5 Ensuring Cloud Storage bucket 'gs://${BUCKET_NAME}' exists..."
if ! gcloud storage buckets describe "gs://${BUCKET_NAME}" --project="$PROJECT_ID" >/dev/null 2>&1; then
  gcloud storage buckets create "gs://${BUCKET_NAME}" \
    --project="$PROJECT_ID" \
    --location="$REGION" \
    --uniform-bucket-level-access \
    --quiet
else
  echo "    Bucket already exists, skipping creation."
fi

echo "==> 3/5 Ensuring Cloud Run service account '${SA_EMAIL}' exists and has permissions..."
if ! gcloud iam service-accounts describe "$SA_EMAIL" --project="$PROJECT_ID" >/dev/null 2>&1; then
  gcloud iam service-accounts create "$SA_NAME" \
    --project="$PROJECT_ID" \
    --display-name="Recipes Cloud Run" \
    --quiet
  # Brief pause so IAM recognizes the new service account immediately
  sleep 5
else
  echo "    Service account already exists, skipping creation."
fi

gcloud storage buckets add-iam-policy-binding "gs://${BUCKET_NAME}" \
  --member="serviceAccount:${SA_EMAIL}" \
  --role="roles/storage.objectAdmin" \
  --quiet >/dev/null

gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --member="serviceAccount:${SA_EMAIL}" \
  --role="roles/aiplatform.user" \
  --quiet >/dev/null

echo "==> 4/5 Building and deploying to Cloud Run (this takes 1-2 minutes)..."
gcloud run deploy "$SERVICE_NAME" \
  --source . \
  --project="$PROJECT_ID" \
  --region="$REGION" \
  --min-instances=0 \
  --max-instances=1 \
  --memory=1Gi \
  --cpu=1 \
  --iap \
  --no-allow-unauthenticated \
  --service-account="$SA_EMAIL" \
  --set-env-vars="GCP_PROJECT=${PROJECT_ID},GCP_LOCATION=global,BUCKET_NAME=${BUCKET_NAME},GEMINI_MODEL=${GEMINI_MODEL},APP_TITLE=${APP_TITLE}" \
  --quiet

echo "==> 5/5 Granting IAP access to '${USER_EMAIL}'..."
gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --member="user:${USER_EMAIL}" \
  --role="roles/iap.httpsResourceAccessor" \
  --quiet >/dev/null

SERVICE_URL="$(gcloud run services describe "$SERVICE_NAME" --region="$REGION" --project="$PROJECT_ID" --format='value(status.url)')"

echo ""
echo "============================================================"
echo "Deployment complete!"
echo "Service URL: ${SERVICE_URL}"
echo "============================================================"
echo ""
echo "Note for personal GCP projects (no Google Workspace Organization):"
echo "If you see a permission error when opening the URL for the first time,"
echo "open Cloud Console -> Cloud Run -> '${SERVICE_NAME}' -> Security tab"
echo "and finish the one-time IAP toggle if prompted."
