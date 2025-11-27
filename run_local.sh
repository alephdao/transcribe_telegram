#!/bin/bash

# Load environment variables
set -a
source .env
set +a

# Check if ngrok is installed
if ! command -v ngrok &> /dev/null; then
    echo "ngrok is not installed. Please install it first:"
    echo "  brew install ngrok"
    exit 1
fi

# Configure ngrok auth token if set
if [ -n "$NGROK_AUTHTOKEN" ]; then
    ngrok config add-authtoken "$NGROK_AUTHTOKEN" 2>/dev/null
fi

# Start ngrok in the background
echo "Starting ngrok tunnel..."
ngrok http 8080 --log=stdout > /tmp/ngrok.log 2>&1 &
NGROK_PID=$!

# Wait for ngrok to start and get the public URL
sleep 3
NGROK_URL=$(curl -s http://localhost:4040/api/tunnels | python3 -c "import sys, json; tunnels = json.load(sys.stdin)['tunnels']; print(next((t['public_url'] for t in tunnels if t['public_url'].startswith('https')), ''))" 2>/dev/null)

if [ -z "$NGROK_URL" ]; then
    echo "Failed to get ngrok URL. Check /tmp/ngrok.log for details."
    kill $NGROK_PID 2>/dev/null
    exit 1
fi

echo "ngrok URL: $NGROK_URL"

# Set Telegram webhook to ngrok URL
WEBHOOK_URL="${NGROK_URL}/webhook"
echo "Setting Telegram webhook to: $WEBHOOK_URL"
curl -s "https://api.telegram.org/bot${TELEGRAM_TOKEN}/setWebhook?url=${WEBHOOK_URL}"
echo ""

# Function to cleanup on exit
cleanup() {
    echo ""
    echo "Shutting down..."
    kill $NGROK_PID 2>/dev/null

    # Reset webhook to Cloud Run URL
    CLOUD_RUN_URL="https://transcribe-telegram-185657132452.us-east1.run.app/webhook"
    echo "Resetting webhook to Cloud Run: $CLOUD_RUN_URL"
    curl -s "https://api.telegram.org/bot${TELEGRAM_TOKEN}/setWebhook?url=${CLOUD_RUN_URL}"
    echo ""
}
trap cleanup EXIT

# Start the FastAPI server
echo ""
echo "Starting local server on port 8080..."
echo "Press Ctrl+C to stop and reset webhook to Cloud Run"
echo ""
python transcribe.py
