import React from 'react';
import ReactDOM from 'react-dom/client';
import { BrowserRouter } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MotionConfig } from 'framer-motion';
import { Analytics } from '@vercel/analytics/react';
import App from './App.tsx';
import { AuthProvider } from './auth/AuthContext';
import { stripQuery } from './lib/analytics';
import './index.css';

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      refetchOnWindowFocus: false,
      retry: 1,
    },
  },
});

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        {/* `reducedMotion="user"` is the one switch that makes every motion
            component in the app honour the OS setting: transforms and layout
            animations are dropped to instant, opacity is kept so state changes
            are still legible. Doing it here rather than per-component means a
            new animation cannot forget to opt in. */}
        <MotionConfig reducedMotion="user">
          {/* Inside the query client: signing in or out clears every cached
              query, so one person's builds never flash up for the next. */}
          <AuthProvider>
            <App />
          </AuthProvider>
        </MotionConfig>
      </BrowserRouter>
    </QueryClientProvider>
    {/* Vercel Web Analytics: page views, no cookies. Addresses are sent
        without their query string, which can hold an email address. */}
    <Analytics beforeSend={stripQuery} />
  </React.StrictMode>,
);
