FROM python:3.12-slim

# Install system deps for:
# - ffmpeg
# - PyNaCl (libsodium)
# - basic build/ssl tooling
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    libsodium23 \
    libffi8 \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Set working directory
WORKDIR /app

# Copy requirements first for better layer caching
COPY requirements.txt .

# Install python deps
RUN pip install --no-cache-dir -r requirements.txt

# Copy bot code (Bot.py, and music.py for /music)
COPY *.py .

# Create sounds directory inside container (will be bind-mounted in Unraid)
RUN mkdir -p /app/sounds

# Run the bot
CMD ["python", "Bot.py"]
