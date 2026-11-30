# Web dashboard

React 19 + TypeScript + Vite, built on [satnaing/shadcn-admin](https://github.com/satnaing/shadcn-admin) (MIT, see `LICENSE`).

```bash
npm install
npm run dev      # http://localhost:5173, proxies /api to http://localhost:8765
npm run build    # set VITE_API_URL to the API origin for production
```

Pages live in `src/features/*`, routes in `src/routes/_app/*`, the API client (with static snapshot fallback) in `src/lib/api.ts`.
