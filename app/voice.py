"""Speech to text for the assistant's line: OpenAI's transcription in the cloud, or Whisper on a Mac."""

import os
import tempfile
from pathlib import Path

HINT = ("Отчёт об учёбе, оценки и сообщения друзьям. Русская или украинская речь. "
        "Имена: Влад, Ира, Ваня, Олег. Темы: Docker, SQL, Python, Linux, React.")


class VoiceUnavailable(Exception):
    pass


def configured() -> bool:
    return bool(os.getenv("OPENAI_API_KEY") or os.getenv("FOF_LOCAL_WHISPER_MODEL"))


def transcribe(audio: bytes) -> str:
    if os.getenv("OPENAI_API_KEY"):
        from openai import OpenAI

        client = OpenAI(timeout=45, max_retries=0)
        result = client.audio.transcriptions.create(
            model=os.getenv("FOF_TRANSCRIBE_MODEL", "gpt-4o-transcribe"),
            file=("speech.m4a", audio, "audio/mp4"), prompt=HINT)
        return result.text.strip()
    if model := os.getenv("FOF_LOCAL_WHISPER_MODEL"):
        import mlx_whisper  # a developer's Mac only

        with tempfile.TemporaryDirectory(prefix="fof-voice-") as directory:
            path = Path(directory) / "speech.m4a"
            path.write_bytes(audio)
            result = mlx_whisper.transcribe(str(path), path_or_hf_repo=model, verbose=None, initial_prompt=HINT)
        return result["text"].strip()
    raise VoiceUnavailable
