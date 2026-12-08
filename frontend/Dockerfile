# --- Build stage ---
FROM mirror.gcr.io/library/node:26-slim@sha256:0266f6c9d930c7e62881a56f737231ea23fc02b0e96703da0784a09032f71389 AS builder

WORKDIR /app

# pnpm version comes from packageManager in package.json.
# Node 25+ no longer bundles corepack.
RUN npm install -g corepack@0.36.0 && corepack enable
COPY package.json pnpm-lock.yaml pnpm-workspace.yaml ./
RUN pnpm install --frozen-lockfile

COPY . .

# No build args: config is runtime-only (TBD_* env, see lib/runtime-config.ts), so one
# image serves every environment. Canonical list: docs/operations/ENVIRONMENT.md.
ENV NEXT_TELEMETRY_DISABLED=1
RUN pnpm build

# --- Runtime stage ---
FROM mirror.gcr.io/library/node:26-slim@sha256:0266f6c9d930c7e62881a56f737231ea23fc02b0e96703da0784a09032f71389 AS runner

WORKDIR /app

ENV NODE_ENV=production
ENV NEXT_TELEMETRY_DISABLED=1

RUN addgroup --system --gid 1001 nodejs && \
    adduser --system --uid 1001 nextjs

# Copy standalone server + static assets from build
COPY --from=builder /app/.next/standalone ./
COPY --from=builder /app/.next/static ./.next/static
COPY --from=builder /app/public ./public

# The only baked value (RELEASE_CONTRACT.md section 3): build-image passes it,
# lib/runtime-config.ts reads it. After the COPYs so they stay cached. A plain build gets "dev".
ARG APP_VERSION=dev
ENV TBD_APP_VERSION=$APP_VERSION

USER nextjs

EXPOSE 3000

CMD ["node", "server.js"]
