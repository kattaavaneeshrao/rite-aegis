# The Aegis console: built with Node, served by nginx, which also forwards /api to the backend so the browser only
# ever talks to one origin (the backend's session cookie and CSRF token then just work).
FROM node:20.20.2-alpine AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY index.html tsconfig.json vite.config.ts ./
COPY public ./public
COPY src ./src
RUN npm run build

# The same nginx, built to run as an ordinary user (101) on port 8080, never as root.
FROM nginxinc/nginx-unprivileged:1.27.3-alpine
# Alpine's security fixes published since the base image was built, so a stale base image doesn't fail
# the image scan. CI passes the day as APT_REFRESH, so this layer is rebuilt daily, not cached for ever.
USER root
ARG APT_REFRESH=""
RUN echo "Alpine fixes as of ${APT_REFRESH:-this build}" && apk upgrade --no-cache
USER 101
COPY nginx/default.conf.template /etc/nginx/templates/default.conf.template
COPY --from=build /app/dist /usr/share/nginx/html
# The backend's address: "backend" in aegisrite-service's compose network and in the Kubernetes
# namespace they share (the Helm chart sets it too).
ENV AEGIS_BACKEND=http://backend:8000
# The image fills NGINX_LOCAL_RESOLVERS from /etc/resolv.conf, for the template's resolver line.
ENV NGINX_ENTRYPOINT_LOCAL_RESOLVERS=1
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s --retries=3 CMD wget -qO- http://127.0.0.1:8080/healthz || exit 1
