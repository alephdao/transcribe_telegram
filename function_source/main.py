import os
import json
import logging
import base64
import tempfile
import asyncio
import time
import threading
from telegram import Update, Bot
from telegram.ext import Application, MessageHandler, filters, CommandHandler
import google.generativeai as genai
import aiohttp
from google.generativeai.types import HarmCategory, HarmBlockThreshold
from google.api_core import retry
import gc
from contextlib import contextmanager
import functions_framework
from flask import Request

# Set up logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

def get_deployment_mode():
    """Get deployment mode from environment variable"""
    return os.getenv('DEPLOYMENT_MODE', 'local')

DEPLOYMENT_MODE = get_deployment_mode()

def get_credentials():
    """
    Get credentials from environment variables (populated by Cloud Function from Secret Manager)
    Returns tuple of (bot_token, google_ai_api_key)
    """
    bot_token = os.getenv("galebach_transcriber_bot_token")
    google_ai_api_key = os.getenv("GOOGLE_AI_API_KEY")

    if not bot_token or not google_ai_api_key:
        raise ValueError("Missing required credentials")

    return bot_token, google_ai_api_key

BOT_TOKEN, GOOGLE_AI_API_KEY = get_credentials()

# Initialize Gemini
genai.configure(api_key=GOOGLE_AI_API_KEY)

# Add a context manager for model handling
@contextmanager
def model_context():
    """
    Context manager to handle model initialization and cleanup with safety settings
    """
    try:
        model = genai.GenerativeModel('models/gemini-2.0-flash',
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

# Update the prompt to be more specific
TRANSCRIPTION_PROMPT = """Transcribe this audio accurately in its original language.

If there are multiple speakers, identify and label them as 'Speaker 1:', 'Speaker 2:', etc.

Do not include any headers, titles, or additional text - only the transcription itself.

When transcribing, add line breaks between different paragraphs or distinct segments of speech to improve readability."""

# Supported audio MIME types
SUPPORTED_AUDIO_TYPES = {
    'audio/mpeg',        # .mp3
    'audio/wav',         # .wav
    'audio/ogg',         # .ogg
    'audio/x-m4a',       # .m4a
    'audio/mp4',         # .mp4 audio
    'audio/x-wav',       # alternative wav
    'audio/webm',        # .webm
    'audio/aac',         # .aac
    'audio/x-aac',       # alternative aac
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

        # Retry logic for rate limits (429 errors)
        max_retries = 3
        retry_delay = 2  # Start with 2 seconds
        transcript = None

        for attempt in range(max_retries):
            try:
                with model_context() as current_model:
                    response = current_model.generate_content(content_parts)

                    # Check if response is valid
                    if not response.candidates:
                        logger.error("Gemini returned empty response - possible safety filter block")
                        raise Exception("Audio could not be transcribed. The content may have been blocked by safety filters or the audio format is not supported.")

                    # Check if response was blocked
                    if hasattr(response, 'prompt_feedback') and response.prompt_feedback.block_reason:
                        block_reason = response.prompt_feedback.block_reason
                        logger.error(f"Content blocked by Gemini: {block_reason}")
                        raise Exception(f"Content was blocked by safety filters: {block_reason}")

                    transcript = response.text
                    break  # Success, exit retry loop

            except Exception as api_error:
                error_str = str(api_error)

                # Handle rate limits
                if "429" in error_str or "Resource exhausted" in error_str:
                    if attempt < max_retries - 1:
                        logger.warning(f"Rate limit hit (attempt {attempt + 1}/{max_retries}), retrying in {retry_delay}s...")
                        time.sleep(retry_delay)
                        retry_delay *= 2  # Exponential backoff
                        continue
                    else:
                        raise Exception("Gemini API rate limit exceeded. Please wait a moment and try again.")

                # Handle empty response errors
                elif "response.parts" in error_str or "candidates" in error_str:
                    logger.error(f"Empty response from Gemini: {error_str}")
                    raise Exception("Could not transcribe audio. The audio may be too short, corrupted, or in an unsupported format.")

                # All other errors, re-raise
                else:
                    raise

        # Check if we got a transcript
        if transcript is None:
            raise Exception("Failed to get transcript from Gemini after all retries.")

        # Log original transcript
        logger.info("Original transcript from Gemini:")
        logger.info("-" * 50)
        logger.info(transcript)
        logger.info("-" * 50)

        # Remove any variations of transcription headers
        transcript = transcript.replace("# Transcription\n\n", "")
        transcript = transcript.replace("Okay, here is the transcription:\n", "")
        transcript = transcript.replace("Here's the transcription:\n", "")
        transcript = transcript.strip()

        # Count actual speaker labels using a more precise pattern
        speaker_labels = set()
        for line in transcript.split('\n'):
            if line.strip().startswith(('Speaker ', '**Speaker ')):
                for i in range(1, 10):
                    if f"Speaker {i}:" in line or f"**Speaker {i}:**" in line:
                        speaker_labels.add(i)

        # Log number of speakers detected
        logger.info(f"Number of unique speakers detected: {len(speaker_labels)}")
        logger.info(f"Speaker numbers found: {sorted(list(speaker_labels))}")

        # Only remove speaker labels if there's exactly one speaker
        if len(speaker_labels) == 1:
            transcript = transcript.replace("**Speaker 1:**", "")
            transcript = transcript.replace("Speaker 1:", "")
            transcript = transcript.strip()

        # Log cleaned transcript
        logger.info("Cleaned transcript:")
        logger.info("-" * 50)
        logger.info(transcript)
        logger.info("-" * 50)

        return transcript

    except Exception as e:
        logger.error(f"Error transcribing audio: {str(e)}")
        raise
    finally:
        gc.collect()

async def start(update, context):
    """
    Handle the /start command.
    """
    welcome_message = (
        "Hello! I can transcribe audio files for you.\n\n"
        "Supported formats:\n"
        "- Voice messages\n"
        "- Audio files (.mp3, .wav, .ogg, .m4a, .aac, etc.)\n\n"
        "Just send me any audio file and I'll transcribe it for you!"
    )
    await update.message.reply_text(welcome_message)

async def download_file(file):
    """
    Download a file from Telegram servers.
    """
    file_obj = await file.get_file()
    async with aiohttp.ClientSession() as session:
        async with session.get(file_obj.file_path) as response:
            return await response.read()

async def send_transcript(update, transcript):
    """
    Send transcript either as a message or file depending on length.
    Max Telegram message length is 4096 characters.
    """
    message = update.message if update.message else update.callback_query.message

    if len(transcript) <= 4096:
        escaped_transcript = transcript.replace('.', '\\.').replace('-', '\\-').replace('!', '\\!').replace('(', '\\(').replace(')', '\\)')

        await message.reply_text(
            escaped_transcript,
            parse_mode='MarkdownV2'
        )
        return

    # Otherwise, send as file
    if hasattr(message, 'voice'):
        original_filename = f"voice_message_{message.date.strftime('%Y%m%d_%H%M%S')}"
    else:
        original_filename = os.path.splitext(message.audio.file_name)[0] if hasattr(message, 'audio') else "transcript"

    with tempfile.NamedTemporaryFile(mode='w', suffix='.md', delete=False) as temp_file:
        temp_file.write(transcript)
        temp_file_path = temp_file.name

    try:
        await message.reply_document(
            document=open(temp_file_path, 'rb'),
            filename=f"{original_filename}.md",
            caption="Here's your transcript as a markdown file."
        )
    finally:
        os.unlink(temp_file_path)

async def handle_audio(update, context):
    """
    Handle incoming audio files and voice messages.
    """
    try:
        if update.message.audio and update.message.audio.mime_type not in SUPPORTED_AUDIO_TYPES:
            await update.message.reply_text(
                f"Sorry, the format {update.message.audio.mime_type} is not supported. "
                "Please send a common audio format like MP3, WAV, OGG, or M4A."
            )
            return

        audio_file = update.message.voice or update.message.audio
        file_type = "voice message" if update.message.voice else f"audio file ({update.message.audio.mime_type})"

        processing_msg = await update.message.reply_text(
            f"Processing your {file_type}... Please wait."
        )

        try:
            logger.info("Downloading audio file")
            audio_data = await download_file(audio_file)
            logger.info(f"Downloaded audio file, size: {len(audio_data)} bytes")

            logger.info("Starting transcription")
            transcript = await transcribe_audio(audio_data)
            logger.info("Transcription completed")

            await processing_msg.delete()
            await send_transcript(update, transcript)

        except Exception as e:
            logger.error(f"Error processing audio: {str(e)}", exc_info=True)
            error_message = (
                "Sorry, there was an error processing your audio file.\n"
                f"Error: {str(e)}\n\n"
                "Note: telegram bots have a 20MB file limit. telegram API allows 2GB."
            )
            await processing_msg.edit_text(error_message)

    except Exception as e:
        logger.error(f"Error handling audio file: {str(e)}")
        await update.message.reply_text(
            f"Sorry, there was an error processing your audio file. Error: {str(e)}"
        )

# Global application instance
application = None

def get_application():
    """Get or create the Application instance"""
    global application
    if application is None:
        application = Application.builder().token(BOT_TOKEN).build()
        application.add_handler(CommandHandler("start", start))
        application.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, handle_audio))
    return application


def process_update_in_background(update_data):
    """Process the Telegram update in a background thread."""
    try:
        app = get_application()
        update = Update.de_json(update_data, app.bot)

        async def process():
            async with app:
                await app.initialize()
                await app.process_update(update)

        asyncio.run(process())
        logger.info("Background processing completed successfully")
    except Exception as e:
        logger.error(f"Error in background processing: {str(e)}", exc_info=True)


@functions_framework.http
def webhook(request: Request):
    """
    Cloud Function entry point for handling Telegram webhooks.
    Returns 200 immediately to prevent Telegram retry loops,
    then processes the update in a background thread.
    """
    try:
        # Only accept POST requests
        if request.method != 'POST':
            return ('Method Not Allowed', 405)

        # Get the update from Telegram
        update_data = request.get_json()
        logger.info(f"Received update: {update_data.get('update_id', 'unknown')}")

        # Launch processing in a background thread so we can return 200 immediately
        thread = threading.Thread(target=process_update_in_background, args=(update_data,))
        thread.start()

        # Return 200 immediately to Telegram to prevent retry loops
        return ('OK', 200)

    except Exception as e:
        logger.error(f"Error processing webhook: {str(e)}", exc_info=True)
        # Still return 200 to prevent Telegram retries
        return ('OK', 200)
