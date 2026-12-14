#!/bin/zsh
set -eu
umask 077
cd "${0:A:h}"
exec ./vkmsg chat
