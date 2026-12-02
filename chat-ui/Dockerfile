# buildctl ... --local context=. --local dockerfile=. --output type=image,name=docker.io/local/chat-ui:dev
FROM docker.io/nginxinc/nginx-unprivileged:1.31.7-alpine
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY site /usr/share/nginx/html
