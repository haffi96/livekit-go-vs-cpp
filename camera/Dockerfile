FROM ubuntu:noble
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3-gi gir1.2-gst-plugins-base-1.0 gstreamer1.0-tools gstreamer1.0-plugins-base \
    gstreamer1.0-plugins-bad gstreamer1.0-x fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY encode_loop.sh /app/
RUN ./encode_loop.sh /app
COPY camera.py lkts.py cameras.json /app/
ENV PYTHONUNBUFFERED=1
ENTRYPOINT ["python3", "/app/camera.py"]
