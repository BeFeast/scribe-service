# Nightly backup sidecar for scribe.
#
# Runs a cron loop (03:00 daily) that:
#   1. pg_dumps the scribe DB to /backups/db/scribe-<date>.sql.gz
#   2. exports every done Transcript to /backups/transcripts/<id>-<slug>/{summary,transcript}.md
#   3. prunes anything in /backups older than $RETENTION_DAYS (default 30)
#
# Reads SCRIBE_DATABASE_URL + SCRIBE_BASE_URL from env. Keep this image
# tiny: the postgres 18 alpine image already has pg_dump 18 + libc + tzdata; add
# only the few extras we need (cron, bash, jq, curl, tini, findutils).

# When updating the base image below, run
# `docker buildx imagetools inspect <image:tag>` and copy the top-level
# index digest. Verify that it includes linux/amd64 and linux/arm64.
FROM postgres:18.7-alpine@sha256:8b91ad9fee480dd9c050dd82285299bd6922db2a7cf19afb00fdb936ec561ce5

ENV TZ=UTC \
    RETENTION_DAYS=30 \
    BACKUP_ROOT=/backups

RUN apk add --no-cache \
      bash \
      ca-certificates \
      coreutils \
      curl \
      dcron \
      findutils \
      jq \
      tini \
      tzdata

COPY backup.sh /usr/local/bin/scribe-backup
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
COPY crontab /etc/cron.d/scribe-backup

RUN chmod +x /usr/local/bin/scribe-backup /usr/local/bin/entrypoint.sh \
    && crontab /etc/cron.d/scribe-backup \
    && rm /etc/cron.d/scribe-backup

# The postgres alpine base sets USER postgres for its own entrypoint —
# we don't want that; cron + write to /backups need root inside this image.
USER root

ENTRYPOINT ["/sbin/tini", "--", "/usr/local/bin/entrypoint.sh"]
