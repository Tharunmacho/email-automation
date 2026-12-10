# syntax=docker/dockerfile:1

FROM node:22-alpine AS dependencies

RUN apk add --no-cache libc6-compat
WORKDIR /app

# Keep dependency installation cached until the lockfile changes.
COPY package.json package-lock.json ./
RUN npm ci


FROM node:22-alpine AS builder

WORKDIR /app
ENV NEXT_TELEMETRY_DISABLED=1

COPY --from=dependencies /app/node_modules ./node_modules
COPY . .

# NEXT_PUBLIC variables are compiled into the browser bundle. This default is
# PlaceDesk's own API; override it when building for another environment. It
# must never name the Adira backend: this branch inherited that default once,
# and the PlaceDesk site signed people into Adira's live CRM.
ARG NEXT_PUBLIC_API_BASE=https://api.placedesk.in
ENV NEXT_PUBLIC_API_BASE=${NEXT_PUBLIC_API_BASE}

# An empty value intentionally selects same-origin requests. Any non-empty
# value must be an absolute browser URL; otherwise fetch() treats it as a path
# on the frontend host and the image deploys successfully but cannot reach the
# API.
RUN node -e "const value = process.env.NEXT_PUBLIC_API_BASE; if (value) { const url = new URL(value); if (!['http:', 'https:'].includes(url.protocol)) throw new Error('NEXT_PUBLIC_API_BASE must use http:// or https://') }"

RUN npm run build


FROM node:22-alpine AS runner

RUN apk add --no-cache libc6-compat \
    && addgroup --system --gid 1001 nodejs \
    && adduser --system --uid 1001 nextjs

WORKDIR /app
ENV NODE_ENV=production \
    NEXT_TELEMETRY_DISABLED=1 \
    HOSTNAME=0.0.0.0 \
    PORT=3000

# Standalone output contains the production server and only the traced modules
# it needs. Public and static assets are copied separately by Next.js design.
COPY --from=builder --chown=nextjs:nodejs /app/public ./public
COPY --from=builder --chown=nextjs:nodejs /app/.next/standalone ./
COPY --from=builder --chown=nextjs:nodejs /app/.next/static ./.next/static

USER nextjs
EXPOSE 3000

CMD ["node", "server.js"]
