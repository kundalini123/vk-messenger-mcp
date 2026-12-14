#!/bin/zsh
set -eu
umask 077
cd "${0:A:h}"
print "Подтвердите вход в отдельном окне ВКонтакте. Не передавайте код в чат."
if ./vkmsg login; then
    print "Вход выполнен. Для просмотра диалогов запустите VK Messenger.command."
else
    print "Вход не подтверждён."
fi
read -r '?Нажмите Enter, чтобы закрыть окно. '
