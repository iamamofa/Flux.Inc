import { Container, getContainer } from "@cloudflare/containers";

// Only these strings are forwarded; Worker bindings and account credentials are not.
const CONTAINER_ENV_NAMES = [
  "FLUX_SECRET_KEY",
  "FLUX_DEBUG",
  "FLUX_ALLOWED_HOSTS",
  "FLUX_CSRF_TRUSTED_ORIGINS",
  "FLUX_SITE_URL",
  "FLUX_TRUST_PROXY",
  "FLUX_SSL_REDIRECT",
  "FLUX_HSTS_SECONDS",
  "FLUX_CLAMAV_ENABLED",
  "FLUX_CLAMAV_SOCKET",
  "DATABASE_URL",
  "FLUX_MEDIA_STORAGE",
  "R2_ACCOUNT_ID",
  "R2_BUCKET_NAME",
  "R2_ACCESS_KEY_ID",
  "R2_SECRET_ACCESS_KEY",
  "FLUX_EMAIL_HOST",
  "FLUX_EMAIL_PORT",
  "FLUX_EMAIL_USER",
  "FLUX_EMAIL_PASSWORD",
  "FLUX_EMAIL_SSL",
  "FLUX_EMAIL_TLS",
  "FLUX_FROM_EMAIL",
];

export class FluxContainer extends Container {
  defaultPort = 8080;
  sleepAfter = "10m";

  constructor(ctx, env) {
    super(ctx, env);
    this.envVars = Object.fromEntries(
      CONTAINER_ENV_NAMES.filter((name) => typeof env[name] === "string").map(
        (name) => [name, env[name]],
      ),
    );
  }
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const headers = new Headers(request.headers);
    // Django trusts only values the Worker derives from the incoming URL.
    headers.set("Host", url.host);
    headers.set("X-Forwarded-Host", url.host);
    headers.set("X-Forwarded-Proto", url.protocol.slice(0, -1));
    headers.delete("Forwarded");

    const forwardedRequest = new Request(request, { headers });
    // One stable container for the initial deployment. PostgreSQL/R2 hold all data.
    return getContainer(env.FLUX_CONTAINER, "flux").fetch(forwardedRequest);
  },
};
