/** @type {import('next').NextConfig} */
const nextConfig = {
  reactStrictMode: true,
  // Note: `output: 'standalone'` was dropped because Next 15's CSS pipeline
  // emits zero stylesheets under standalone mode for our setup. The container
  // image is slightly larger as a result (~250 MB instead of ~150 MB) but the
  // page actually has CSS, which beats the alternative.
  async rewrites() {
    const apiBase = process.env.API_PROXY_TARGET || 'http://127.0.0.1:8077';
    return [
      { source: '/api/:path*', destination: `${apiBase}/api/:path*` },
      // A2A (Agent2Agent): other agents reach this one at the site origin.
      { source: '/.well-known/agent-card.json', destination: `${apiBase}/.well-known/agent-card.json` },
      { source: '/.well-known/agent.json', destination: `${apiBase}/.well-known/agent.json` },
      { source: '/a2a', destination: `${apiBase}/a2a` },
      { source: '/a2a/:path*', destination: `${apiBase}/a2a/:path*` },
    ];
  },
};

export default nextConfig;
