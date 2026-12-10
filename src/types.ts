export type Point = [number, number]
export type Box = [number, number, number, number]

export interface Evidence {
  id: string
  text: string
  page: number
  box: Box
  source: string
  kind: 'connector' | 'node' | 'dimension' | 'housing'
  verified_by?: 'Automatic' | 'Reviewer'
  key?: string
  value_mm?: string | null
  unit?: string | null
  tolerance?: string | null
  reference?: boolean
  span?: [string, string]
  trace?: Point[]
  endpoint?: Point
  variant?: 'applicable' | 'unknown' | 'other'
  variant_label?: string
  variant_box?: Box
  housing_label?: string
  housing_box?: Box
}

export interface Connector {
  key: string
  name: string
  line: number
  condition: string
  candidates: string[]
  housing_evidence: string[]
  label_status: string
  placement_status: string
  variant_status: string
  placement?: Evidence
}

export interface Pair {
  id: string
  start: string
  end: string
  nodes: string[]
  lines: number[]
  conditions: string[]
  length: string | null
  status: string
  spans: Evidence[]
  gaps: [string, string][]
}

export interface Recipe {
  id: string
  state: 'processing' | 'ready' | 'failed'
  error: string
  files: { dsi: string; drawing: string }
  harness: { part: string; revision: string; customer: string; branches: number }
  names: Record<string, string>
  pages?: { width: number; height: number; rotation: number }[]
  identity?: { found: boolean; multiple: boolean; mismatch: boolean; markings: string[] }
  notes?: string[]
  connectors?: Connector[]
  pairs?: Pair[]
  evidence?: Record<string, Evidence>
  changed: string[]
}

export async function request(url: string, options?: RequestInit): Promise<Recipe> {
  const response = await fetch(url, options)
  const data = await response.json().catch(() => null)
  if (!response.ok) throw new Error(typeof data?.detail === 'string' ? data.detail : 'The local service could not complete the request.')
  if (!data) throw new Error('The local service returned an unreadable result.')
  return data
}
