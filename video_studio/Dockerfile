FROM python:3.11-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg espeak-ng fonts-dejavu-core libsndfile1 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu torch==2.6.0 && pip install --no-cache-dir -r requirements.txt && python -c "import torch; assert torch.version.cuda is None"
RUN python -m spacy download en_core_web_sm && python -c "import spacy; spacy.load('en_core_web_sm')"
COPY studio.py .
RUN mkdir /output && useradd -m studio && chown studio:studio /output
USER studio
ENV OUTPUT_DIR=/output OMP_NUM_THREADS=2 MKL_NUM_THREADS=2
EXPOSE 8080
CMD ["python","studio.py"]
