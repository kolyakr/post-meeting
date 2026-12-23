"""Internal HTTP adapter for the n8n recording intake workflow."""
import base64
import binascii
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path

from intake import convert_to_flac, groq_transcriber, process_recording, shrink_to_limit


def process_request(request, persist, convert, transcribe, record_error, upload_limit, silence_threshold, identify=None, shrink=None):
    try:
        metadata = request["metadata"]
        tracks = [{"speaker": track["speaker"], "content": base64.b64decode(track["data"], validate=True)}
                  for track in request["tracks"]]
    except (KeyError, TypeError, ValueError, binascii.Error) as exc:
        raise ValueError("Invalid intake request") from exc
    return process_recording(metadata, tracks, persist, convert, transcribe, record_error, upload_limit, silence_threshold, identify, shrink)


def voice_identifier(folder, model):
    """Name speakers with the samples in the folder; None when no samples were given."""
    if not any(Path(folder).glob("[!.]*")):
        return None
    import voices
    embed = voices.load_model(model)

    def identify(content, segments, roster):
        known = voices.load_samples(folder, roster, embed, voices.decode)
        return voices.name_segments(voices.decode(content), segments, known, embed)
    return identify


def main():
    import psycopg

    database = {"host": "postgres", "dbname": "meetings", "user": "meeting_writer",
                "password": os.environ["WORKFLOW_DB_PASSWORD"]}
    def provider(content):
        return groq_transcriber(os.environ.get("GROQ_API_KEY", ""))(content)
    upload_limit = int(os.environ.get("GROQ_UPLOAD_LIMIT_BYTES", "25000000"))
    silence_threshold = float(os.environ.get("NO_SPEECH_THRESHOLD", "0.6"))
    request_limit = int(os.environ.get("INTAKE_REQUEST_LIMIT_BYTES", "100000000"))

    identify = voice_identifier(os.environ.get("VOICES_DIR", "/voices"), os.environ.get("VOICE_MODEL", "/models/voice.onnx"))

    def persist(payload):
        with psycopg.connect(**database) as conn:
            return conn.execute("SELECT meeting_app.accept_upload(%s::jsonb)", (json.dumps(payload),)).fetchone()[0]

    def record_error(identity, reason):
        with psycopg.connect(**database) as conn:
            conn.execute("SELECT meeting_app.record_intake_error(%s, %s, %s)",
                         (identity["meeting_id"], identity["part_id"], reason)).fetchone()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path != "/recording":
                self.send_error(404)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length <= 0 or length > request_limit:
                    raise ValueError("Invalid request size")
                payload = json.loads(self.rfile.read(length))
                result = process_request(payload, persist, convert_to_flac, provider, record_error,
                                         upload_limit, silence_threshold, identify, shrink_to_limit)
                with psycopg.connect(**database) as conn:
                    conn.execute("SELECT meeting_app.complete_intake(%s::jsonb)", (json.dumps(result),)).fetchone()
            except (ValueError, KeyError, TypeError, UnicodeError):
                self.send_error(400, "Recording intake rejected")
                return
            except Exception:
                self.send_error(500, "Recording intake unavailable")
                return
            content = json.dumps(result, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def log_message(self, format, *args):
            pass

    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()


if __name__ == "__main__":
    main()
