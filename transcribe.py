import os
import time
import base64
import gc
import tempfile
from contextlib import contextmanager

from fastapi import FastAPI, Request
import httpx
import google.generativeai as genai
from google.generativeai.types import HarmCategory, HarmBlockThreshold
from dotenv import load_dotenv
import logging

# Set up logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Load environment variables
load_dotenv()

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
GOOGLE_AI_API_KEY = os.getenv("GOOGLE_AI_API_KEY")

if not TELEGRAM_TOKEN or not GOOGLE_AI_API_KEY:
    raise ValueError("Missing required credentials: TELEGRAM_TOKEN and GOOGLE_AI_API_KEY")

TELEGRAM_API = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"

# Initialize Gemini
genai.configure(api_key=GOOGLE_AI_API_KEY)

# FastAPI app
app = FastAPI()


@contextmanager
def model_context():
    """
    Context manager to handle model initialization and cleanup with safety settings
    """
    try:
        model = genai.GenerativeModel('models/gemini-3-flash-preview',
            safety_settings={
                HarmCategory.HARM_CATEGORY_HATE_SPEECH: HarmBlockThreshold.BLOCK_ONLY_HIGH,
                HarmCategory.HARM_CATEGORY_HARASSMENT: HarmBlockThreshold.BLOCK_ONLY_HIGH,
                HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT: HarmBlockThreshold.BLOCK_ONLY_HIGH,
            }
        )
        yield model
    finally:
        del model
        gc.collect()


TRANSCRIPTION_PROMPT = """Transcribe this audio accurately in its original language.

If there are multiple speakers, identify and label them as 'Speaker 1:', 'Speaker 2:', etc.

Do not include any headers, titles, or additional text - only the transcription itself.

When transcribing, add line breaks between different paragraphs or distinct segments of speech to improve readability."""

SUPPORTED_AUDIO_TYPES = {
    'audio/mpeg',
    'audio/wav',
    'audio/ogg',
    'audio/x-m4a',
    'audio/mp4',
    'audio/x-wav',
    'audio/webm',
    'audio/aac',
    'audio/x-aac',
}


async def transcribe_audio(audio_data):
    """
    Transcribe audio data using Gemini API with retry logic for rate limits
    """
    try:
        audio_base64 = base64.b64encode(audio_data).decode('utf-8')
        content_parts = [
            {"text": TRANSCRIPTION_PROMPT},
            {
                "inline_data": {
                    "mime_type": "audio/mp4",
                    "data": audio_base64
                }
            }
        ]

        max_retries = 3
        retry_delay = 2
        transcript = None

        for attempt in range(max_retries):
            try:
                with model_context() as current_model:
                    response = current_model.generate_content(content_parts)

                    if not response.candidates:
                        logger.error("Gemini returned empty response - possible safety filter block")
                        raise Exception("Audio could not be transcribed. The content may have been blocked by safety filters or the audio format is not supported.")

                    if hasattr(response, 'prompt_feedback') and response.prompt_feedback.block_reason:
                        block_reason = response.prompt_feedback.block_reason
                        logger.error(f"Content blocked by Gemini: {block_reason}")
                        raise Exception(f"Content was blocked by safety filters: {block_reason}")

                    transcript = response.text
                    break

            except Exception as api_error:
                error_str = str(api_error)

                if "429" in error_str or "Resource exhausted" in error_str:
                    if attempt < max_retries - 1:
                        logger.warning(f"Rate limit hit (attempt {attempt + 1}/{max_retries}), retrying in {retry_delay}s...")
                        time.sleep(retry_delay)
                        retry_delay *= 2
                        continue
                    else:
                        raise Exception("Gemini API rate limit exceeded. Please wait a moment and try again.")

                elif "response.parts" in error_str or "candidates" in error_str:
                    logger.error(f"Empty response from Gemini: {error_str}")
                    raise Exception("Could not transcribe audio. The audio may be too short, corrupted, or in an unsupported format.")

                else:
                    raise

        if transcript is None:
            raise Exception("Failed to get transcript from Gemini after all retries.")

        logger.info("Original transcript from Gemini:")
        logger.info("-" * 50)
        logger.info(transcript)
        logger.info("-" * 50)

        # Clean up transcript
        transcript = transcript.replace("# Transcription\n\n", "")
        transcript = transcript.replace("Okay, here is the transcription:\n", "")
        transcript = transcript.replace("Here's the transcription:\n", "")
        transcript = transcript.strip()

        # Count speaker labels
        speaker_labels = set()
        for line in transcript.split('\n'):
            if line.strip().startswith(('Speaker ', '**Speaker ')):
                for i in range(1, 10):
                    if f"Speaker {i}:" in line or f"**Speaker {i}:**" in line:
                        speaker_labels.add(i)

        logger.info(f"Number of unique speakers detected: {len(speaker_labels)}")

        # Remove speaker labels if only one speaker
        if len(speaker_labels) == 1:
            transcript = transcript.replace("**Speaker 1:**", "")
            transcript = transcript.replace("Speaker 1:", "")
            transcript = transcript.strip()

        return transcript

    except Exception as e:
        logger.error(f"Error transcribing audio: {str(e)}")
        raise
    finally:
        gc.collect()


async def send_message(chat_id: int, text: str, parse_mode: str = None):
    """Send a message back to the user."""
    async with httpx.AsyncClient() as client:
        payload = {"chat_id": chat_id, "text": text}
        if parse_mode:
            payload["parse_mode"] = parse_mode
        await client.post(f"{TELEGRAM_API}/sendMessage", json=payload)


async def send_document(chat_id: int, document_bytes: bytes, filename: str, caption: str = None):
    """Send a document to the user."""
    async with httpx.AsyncClient() as client:
        files = {"document": (filename, document_bytes, "text/markdown")}
        data = {"chat_id": chat_id}
        if caption:
            data["caption"] = caption
        await client.post(f"{TELEGRAM_API}/sendDocument", files=files, data=data)


async def download_telegram_file(file_id: str) -> bytes:
    """Download a file from Telegram servers."""
    async with httpx.AsyncClient() as client:
        # Get file path
        response = await client.get(f"{TELEGRAM_API}/getFile", params={"file_id": file_id})
        file_info = response.json()

        if not file_info.get("ok"):
            raise Exception(f"Failed to get file info: {file_info}")

        file_path = file_info["result"]["file_path"]

        # Download file
        file_url = f"https://api.telegram.org/file/bot{TELEGRAM_TOKEN}/{file_path}"
        file_response = await client.get(file_url)
        return file_response.content


async def send_transcript(chat_id: int, transcript: str, original_filename: str = "transcript"):
    """
    Send transcript either as a message or file depending on length.
    Max Telegram message length is 4096 characters.
    """
    if len(transcript) <= 4096:
        # Escape special characters for MarkdownV2
        escaped_transcript = transcript.replace('.', '\\.').replace('-', '\\-').replace('!', '\\!').replace('(', '\\(').replace(')', '\\)')
        await send_message(chat_id, escaped_transcript, parse_mode='MarkdownV2')
    else:
        # Send as file
        document_bytes = transcript.encode('utf-8')
        await send_document(
            chat_id,
            document_bytes,
            f"{original_filename}.md",
            caption="Here's your transcript as a markdown file."
        )


async def handle_audio_message(chat_id: int, file_id: str, file_type: str, mime_type: str = None):
    """Handle incoming audio files and voice messages."""
    try:
        # Check if audio format is supported
        if mime_type and mime_type not in SUPPORTED_AUDIO_TYPES:
            await send_message(
                chat_id,
                f"Sorry, the format {mime_type} is not supported. "
                "Please send a common audio format like MP3, WAV, OGG, or M4A."
            )
            return

        # Send processing message
        await send_message(chat_id, f"Processing your {file_type}... Please wait.")

        # Download and transcribe the audio
        logger.info("Downloading audio file")
        audio_data = await download_telegram_file(file_id)
        logger.info(f"Downloaded audio file, size: {len(audio_data)} bytes")

        logger.info("Starting transcription")
        transcript = await transcribe_audio(audio_data)
        logger.info("Transcription completed")

        # Send transcript
        await send_transcript(chat_id, transcript)

    except Exception as e:
        logger.error(f"Error processing audio: {str(e)}", exc_info=True)
        error_message = (
            "Sorry, there was an error processing your audio file.\n"
            f"Error: {str(e)}\n\n"
            "Note: Telegram bots have a 20MB file limit."
        )
        await send_message(chat_id, error_message)


@app.post("/webhook")
async def webhook(request: Request):
    """Handle incoming Telegram updates."""
    try:
        update = await request.json()
        logger.info(f"Received update: {update.get('update_id')}")

        message = update.get("message", {})
        chat_id = message.get("chat", {}).get("id")

        if not chat_id:
            return {"ok": True}

        # Handle /start command
        if message.get("text") == "/start":
            welcome_message = (
                "Hello! I can transcribe audio files for you.\n\n"
                "Supported formats:\n"
                "- Voice messages\n"
                "- Audio files (.mp3, .wav, .ogg, .m4a, .aac, etc.)\n\n"
                "Just send me any audio file and I'll transcribe it for you!"
            )
            await send_message(chat_id, welcome_message)
            return {"ok": True}

        # Handle voice messages
        voice = message.get("voice")
        if voice:
            await handle_audio_message(
                chat_id,
                voice["file_id"],
                "voice message"
            )
            return {"ok": True}

        # Handle audio files
        audio = message.get("audio")
        if audio:
            await handle_audio_message(
                chat_id,
                audio["file_id"],
                f"audio file ({audio.get('mime_type', 'unknown')})",
                audio.get("mime_type")
            )
            return {"ok": True}

    except Exception as e:
        logger.error(f"Error handling webhook: {e}", exc_info=True)

    # Always return 200 OK to prevent Telegram retries
    return {"ok": True}


@app.get("/health")
async def health():
    """Health check endpoint."""
    return {"status": "ok"}


@app.get("/")
async def root():
    """Root endpoint."""
    return {"message": "Transcription bot is running"}


if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", 8080))
    uvicorn.run(app, host="0.0.0.0", port=port)
