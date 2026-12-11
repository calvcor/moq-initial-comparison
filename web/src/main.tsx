import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import './index.css'
import App from './App.tsx'
import { CampaignPage } from './components/CampaignPage.tsx'
import { LoadCampaignPage } from './components/LoadCampaignPage.tsx'
import { InspectPage } from './components/InspectPage.tsx'
import { installChartCopy } from './lib/chartCopy.ts'

// «Copiar imagen» de una gráfica da textos oscuros sobre fondo blanco, para documentos (lib/chartCopy.ts)
installChartCopy()

// Sin enrutador: las páginas de campañas de medida (/campaign), de carga (/load) y el inspector de MoQ (/inspect) son
// las únicas otras
const path = window.location.pathname
const page = path.startsWith('/campaign') ? <CampaignPage /> : path.startsWith('/load') ? <LoadCampaignPage /> : path.startsWith('/inspect') ? <InspectPage /> : <App />

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    {page}
  </StrictMode>,
)
