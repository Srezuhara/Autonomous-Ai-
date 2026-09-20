import React from 'react'
import ReactDOM from 'react-dom/client'
import App from './App.jsx'
import './index.css'

// The platform owns this file (Phase 27.8): it mounts whatever App the build
// generated. The generated code lives in App.jsx and the components beside it.
ReactDOM.createRoot(document.getElementById('root')).render(
  <React.StrictMode>
    <App />
  </React.StrictMode>,
)
