import mammoth from 'mammoth'

/** .docx → HTML conversion for the preview surfaces (FileOverlay / editor
 *  tab / chat attachment). Mammoth is content-faithful, not
 *  layout-faithful: text, tables, and inline images survive (images
 *  inlined as data URIs); exact pagination/fonts do not — good enough for
 *  reading, not for layout QA. */
export async function docxToHtml(buf: ArrayBuffer): Promise<{ html: string; error?: string }> {
  try {
    const r = await mammoth.convertToHtml({ arrayBuffer: buf }, { convertImage: mammoth.images.dataUri })
    return { html: r.value }
  } catch (e) {
    return { html: '', error: e instanceof Error ? e.message : String(e) }
  }
}
