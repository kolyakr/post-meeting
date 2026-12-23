"""Name the speaker of each phrase of a whole-meeting recording by voice.

Every teammate who agrees keeps one short sample in the voices folder, named by
roster ID or name, such as voices/oksana.m4a. A phrase gets a name only when one
sample is clearly the closest; otherwise its speaker stays unknown and a person decides.
"""
from pathlib import Path
import subprocess
import tempfile
import unicodedata

import numpy as np

RATE = 16000
FRAME = RATE * 30 // 1000
MIN_SCORE = 0.35   # similarity of a phrase to the closest sample
MIN_MARGIN = 0.10  # how much closer it is than the next one
UNKNOWN = "unknown"


def load_model(path, threads=4):
    """Return a function that turns speech samples into a unit voice vector."""
    import sherpa_onnx
    extractor = sherpa_onnx.SpeakerEmbeddingExtractor(
        sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(path), num_threads=threads))

    def embed(samples):
        stream = extractor.create_stream()
        stream.accept_waveform(RATE, samples)
        stream.input_finished()
        vector = np.array(extractor.compute(stream))
        return vector / np.linalg.norm(vector)
    return embed


def decode(content):
    """Read any audio or video bytes as 16 kHz mono samples."""
    # Phone recordings often keep their index at the end, so ffmpeg needs a file, not a pipe.
    with tempfile.NamedTemporaryFile() as source:
        source.write(content)
        source.flush()
        result = subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-i", source.name, "-vn",
                                 "-ar", str(RATE), "-ac", "1", "-f", "s16le", "pipe:1"],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=300)
    return np.frombuffer(result.stdout, np.int16).astype(np.float32) / 32768


def voiced(samples):
    """Keep only the loud frames: silence inside a phrase hides the voice."""
    count = len(samples) // FRAME
    if not count:
        return samples[:0]
    frames = samples[:count * FRAME].reshape(count, FRAME)
    loudness = np.sqrt((frames ** 2).mean(axis=1))
    return frames[loudness > max(0.1 * np.percentile(loudness, 95), 1e-4)].reshape(-1)


def _normal(value):
    return unicodedata.normalize("NFKC", str(value)).casefold().strip()


def load_samples(folder, roster, embed, read):
    """Map roster IDs to voice vectors; read turns a file's bytes into samples."""
    known = {}
    for file in sorted(Path(folder).glob("*")) if Path(folder).is_dir() else []:
        speaker = next((key for key, name in roster.items() if _normal(file.stem) in (_normal(key), _normal(name))), None)
        if speaker is not None and file.is_file():
            known[speaker] = embed(voiced(read(file.read_bytes())))
    return known


def name_segments(samples, segments, known, embed):
    """Return one roster ID or 'unknown' per Whisper segment."""
    def name(speech):
        if len(speech) < RATE * 3 // 10:
            return UNKNOWN
        vector = embed(speech)
        scores = sorted(((float(vector @ other), key) for key, other in known.items()), reverse=True)
        runner_up = scores[1][0] if len(scores) > 1 else -1.0
        return scores[0][1] if scores[0][0] >= MIN_SCORE and scores[0][0] - runner_up >= MIN_MARGIN else UNKNOWN

    names = []
    for segment in segments:
        speech = voiced(samples[max(0, int(segment["start"] * RATE)):int(segment["end"] * RATE)])
        found = name(speech) if known else UNKNOWN
        if found != UNKNOWN and len(speech) >= 3 * RATE:
            # Two people inside one phrase: the halves clearly belong to different voices.
            halves = {name(speech[:len(speech) // 2]), name(speech[len(speech) // 2:])} - {UNKNOWN}
            if len(halves) > 1:
                found = UNKNOWN
        names.append(found)
    return names
