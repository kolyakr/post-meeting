FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir 'psycopg[binary]==3.2.9' 'sherpa-onnx==2.0.4' 'numpy==2.4.6' && mkdir /models
# Speaker voice model (WeSpeaker ResNet34, trained on VoxCeleb).
ADD --checksum=sha256:ce2c5db3fb2c438f1d58de35577c951bc27ea0d41ef74968de4a480a1a59e39b --chmod=0444 \
    https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/wespeaker_en_voxceleb_resnet34_LM.onnx /models/voice.onnx
WORKDIR /app
COPY scripts/intake.py scripts/intake_service.py scripts/voices.py /app/
USER 65534:65534
CMD ["python", "intake_service.py"]
