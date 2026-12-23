#!/bin/bash
# Development setup script

set -e

echo "Setting up Tomato Live development environment..."

# Check for required tools
command -v docker >/dev/null 2>&1 || { echo "Docker is required but not installed."; exit 1; }
command -v docker-compose >/dev/null 2>&1 || { echo "Docker Compose is required but not installed."; exit 1; }

# Copy environment file if not exists
if [ ! -f .env ]; then
    cp .env.example .env
    echo "Created .env from .env.example - please update with your values"
fi

# Start databases
echo "Starting PostgreSQL and Redis..."
docker-compose up -d postgres redis

# Wait for databases to be ready
echo "Waiting for databases..."
sleep 10

# Run migrations
echo "Running database migrations..."
docker-compose exec app alembic upgrade head

echo "Setup complete!"
echo "Start the server with: docker-compose up app"
echo "Start the worker with: docker-compose up worker"
echo "API docs: http://localhost:8000/docs"