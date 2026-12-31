FROM python:3.12-slim-trixie

# Install nginx - update and install in same line, as otherwise different caches
# Don't install vim as a standard, way too many dep
RUN apt-get update -y && apt-get install -y nginx libgdal36 # vim   # libgdal-dev is only needed on the host that creates the SRTM tiles
COPY nginx_server.conf /etc/nginx/sites-enabled

# Install Django
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# EXPOSE 8314

#WORKDIR /cycle_logging/cycle_django
WORKDIR /cycle_django_int

# Only last CMD will be executed

# Without /bin/bash the script wouldn't be executed locally;
# Truncate the log on each start, so the last line only reflects this startup (deploy.py watches it for the
# data import to finish). tee -a instead of >>: python buffers its stdout when not a terminal
CMD : > /cycle_logging/docker_run.log && service nginx restart & /bin/sh -c "sh /cycle_logging/cycle_django/docker_startup.sh 2>&1 | tee -a /cycle_logging/docker_run.log"
