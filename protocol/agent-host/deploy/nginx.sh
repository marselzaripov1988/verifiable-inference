#!/bin/sh
# Печатает настройку nginx, ничего не меняет. Снаружи открываются только
# тексты вопросов `/vi-agents/a<N>/<хеш>.txt`, API сервиса закрыт.
#   sh nginx.sh map       → файл в conf.d (уровень http)
#   sh nginx.sh location  → внутрь нужного server { }
# PUBLIC_URI сервиса тогда https://<домен>/vi-agents
case "${1:-}" in
map)
    echo 'map $uri $vi_agent_port {'
    echo '    default 0;'
    n=1
    while [ $n -le 100 ]; do
        echo "    ~^/vi-agents/a$n/ $((20001 + 2 * n));"
        n=$((n + 1))
    done
    echo '}' ;;
location)
    cat <<'EOF'
location ~ "^/vi-agents/a[0-9]+/[0-9a-f]{64}\.txt$" {
    if ($vi_agent_port = 0) { return 404; }
    limit_except GET { deny all; }
    # Без адреса после порта: путь уходит как пришёл, от него подпись узла.
    proxy_pass http://127.0.0.1:$vi_agent_port;
    proxy_set_header Host $host;
    proxy_cache off;
    access_log off;
}
EOF
    ;;
*) echo "map или location" >&2; exit 2 ;;
esac
