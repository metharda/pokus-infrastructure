#!/bin/sh
# Managed by pinka (images/pg-primary/tests/test_pg.sh). Local changes will be overwritten.
#
# Post-build assertions of `pg-primary`, run inside the build instance.
set -eu
fail() {
  echo "test_pg: $*" >&2
  exit 1
}

systemctl is-active --quiet postgresql.service || fail "PostgreSQL is not running"
pg_isready -q || fail "PostgreSQL does not accept connections"
[ "$(runuser -u postgres -- psql -tAc "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = 'appdb'")" = app ] \
  || fail "the database appdb is missing or not owned by app"
# The certificate's names are encoded: no search for the words of a file finds them.
certificate=$(openssl x509 -in /etc/ssl/certs/ssl-cert-snakeoil.pem -noout -subject -ext subjectAltName)
case $certificate in
  *localhost*DNS:localhost*) ;;
  *) fail "the server's certificate does not name localhost: $certificate" ;;
esac
case $certificate in
  *"$(hostname)"*) fail "the server's certificate names this instance" ;;
esac
logrotate --force /etc/logrotate.conf || fail "logrotate cannot rotate every log"
echo "test_pg: ok"
