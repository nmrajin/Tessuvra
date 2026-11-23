FROM node:24-bookworm-slim AS build
WORKDIR /app
COPY apps/web/package.json apps/web/package-lock.json ./
RUN npm ci
COPY apps/web/ ./
RUN npm run typecheck && npm run build

FROM nginx:stable-alpine
COPY infra/nginx.conf /etc/nginx/conf.d/default.conf
COPY infra/nginx-local-listener.conf /etc/nginx/erp-listener.conf
COPY infra/security-headers.conf /etc/nginx/erp-security-headers.conf
COPY --from=build /app/build/csp.conf /etc/nginx/erp-csp.conf
COPY --from=build /app/build/client/ /usr/share/nginx/html/
EXPOSE 8080
