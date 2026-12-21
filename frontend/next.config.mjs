const backendOrigin = 'http://127.0.0.1:' + (process.env.BACKEND_PORT || '8000');
const supabaseUrl = process.env.NEXT_PUBLIC_SUPABASE_URL;
const remotePatterns = [];

if (supabaseUrl) {
  const { protocol, hostname, port } = new URL(supabaseUrl);

  remotePatterns.push({
    protocol: protocol.replace(':', ''),
    hostname,
    port,
    // Logos only. Generated images are private and served through 24-hour
    // signed URLs (`/storage/v1/object/sign/**`); they are rendered with plain
    // <img> and deliberately NOT allowed here, so the Next.js image optimizer
    // never caches one beyond its signed lifetime.
    pathname: '/storage/v1/object/public/**',
  });
}

/** @type {import('next').NextConfig} */
const nextConfig = {
  output: 'standalone',
  images: {
    remotePatterns,
  },
  async rewrites() {
    return {
      // /mcp must precede the dashboard's dynamic /[brandId] route.
      beforeFiles: ['/mcp', '/.well-known/oauth-protected-resource', '/.well-known/oauth-protected-resource/mcp'].map(source => ({
        source, destination: backendOrigin + source,
      })),
      afterFiles: [],
      fallback: [
        {
          // Build-time destination. Standalone does not re-read next.config at
          // start, so this must match the container default BACKEND_PORT (8000).
          source: '/api/:path*',
          destination: backendOrigin + '/:path*',
        },
      ],
    };
  },
};

export default nextConfig;
