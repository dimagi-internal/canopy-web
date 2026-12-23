import { ConfirmHost } from 'canopy-ui/ui'
import { RouterProvider } from 'react-router-dom'
import { AuthProvider } from './auth/AuthProvider'
import { StepUpDialog } from './auth/StepUpDialog'
import { ThemeProvider } from './theme/ThemeProvider'
import { router } from './router'
import { UpdateBanner } from './pwa/UpdateBanner'

export default function App() {
  return (
    <ThemeProvider>
      <AuthProvider>
        <RouterProvider router={router} />
        {/* The passkey prompt behind every `step_up_required`. */}
        <StepUpDialog />
        {/* "Are you sure?", for every `confirmAction`. */}
        <ConfirmHost />
        <UpdateBanner />
      </AuthProvider>
    </ThemeProvider>
  )
}
