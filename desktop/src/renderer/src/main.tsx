import React from 'react'
import ReactDOM from 'react-dom/client'
import App from './App'
import './index.css'

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <App />
  </React.StrictMode>
)
// First real paint done — hand over from the HTML boot skeleton (index.html)
// with a fade. rAF-in-rAF: the render above is async, this callback runs after
// the browser has actually composited a frame containing the React tree.
requestAnimationFrame(() => requestAnimationFrame(() => {
  const dismiss = (window as { __dismissBootSkeleton?: () => void })
    .__dismissBootSkeleton
  if (dismiss) dismiss()
}))
