declare module 'xlsx' {
  export interface WorkBook {
    SheetNames: string[]
    Sheets: Record<string, unknown>
  }
  export function read(data: ArrayBuffer | string, opts?: Record<string, unknown>): WorkBook
  export function write(workbook: WorkBook, opts?: Record<string, unknown>): ArrayBuffer | Uint8Array | string
  export const utils: {
    sheet_to_json: (sheet: unknown, opts?: Record<string, unknown>) => unknown[][]
    book_new: () => WorkBook
    book_append_sheet: (workbook: WorkBook, sheet: unknown, name?: string) => void
    aoa_to_sheet: (data: unknown[][]) => unknown
    json_to_sheet: (data: Record<string, unknown>[]) => unknown
  }
}

declare module 'vue-element-plus-x/es/Sender/index.js' {
  export { Sender as default } from 'vue-element-plus-x'
}
