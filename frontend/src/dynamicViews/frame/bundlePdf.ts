/**
 * `canopy.pdf` for a workspace app's BUNDLE page: the reader a JSX page has (./pdf.ts), as a file canopy's
 * bundle client (apps/workspace_apps/bundle_client.js) imports on the first call. It runs in the bundle's own
 * sandbox, whose policy names exactly this entry's files (apps/workspace_apps/bundles.py::PDF_ENTRY). A build
 * entry exports nothing, so it leaves its one function on the window.
 */
import { pdfText } from './pdf'

;(window as unknown as { CANOPY_PDF_TEXT: typeof pdfText }).CANOPY_PDF_TEXT = pdfText
