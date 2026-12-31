import type {
  ResumePage,
  ResumeVersionDetail,
  ResumeVersionSummary,
  ResumeWorkspace,
} from '@/types/resume'

const API_BASE = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/+$/, '')

export class ResumeApiError extends Error {
  status: number
  code: string

  constructor(status: number, code: string, message: string) {
    super(message)
    this.name = 'ResumeApiError'
    this.status = status
    this.code = code
  }
}

function apiUrl(path: string): string {
  return `${API_BASE}${path}`
}

function errorFromResponse(status: number, text: string): ResumeApiError {
  let code = `http_${status}`
  let message = `请求失败（HTTP ${status}）`
  try {
    if (text) {
      const payload = JSON.parse(text) as { detail?: unknown }
      const detail = payload.detail
      if (detail && typeof detail === 'object' && !Array.isArray(detail)) {
        const record = detail as { code?: unknown; message?: unknown }
        if (typeof record.code === 'string' && record.code) code = record.code
        if (typeof record.message === 'string' && record.message) message = record.message
      } else if (Array.isArray(detail)) {
        const messages = detail
          .map((item) =>
            item && typeof item === 'object' ? String((item as { msg?: unknown }).msg ?? '') : '',
          )
          .filter(Boolean)
        if (messages.length) message = messages.join('；')
        code = 'validation_error'
      }
    }
  } catch {
    // 只展示受控的业务错误文本，不把响应内容当 HTML。
  }
  return new ResumeApiError(status, code, message)
}

async function requestJson<T>(path: string, init: RequestInit = {}): Promise<T> {
  let response: Response
  const isForm = typeof FormData !== 'undefined' && init.body instanceof FormData
  try {
    response = await fetch(apiUrl(path), {
      cache: 'no-store',
      ...init,
      headers: {
        Accept: 'application/json',
        ...(init.body && !isForm ? { 'Content-Type': 'application/json' } : {}),
        ...(init.headers ?? {}),
      },
    })
  } catch {
    throw new ResumeApiError(0, 'network_error', '无法连接本地后端服务，请确认 FastAPI 已启动。')
  }
  if (!response.ok) throw errorFromResponse(response.status, await response.text().catch(() => ''))
  return (await response.json()) as T
}

export const resumeApi = {
  getWorkspace: () => requestJson<ResumeWorkspace>('/api/resumes/workspace'),
  upload: (file: File, onProgress?: (percent: number | null) => void) =>
    new Promise<ResumeWorkspace>((resolve, reject) => {
      const form = new FormData()
      form.append('file', file, file.name)
      const xhr = new XMLHttpRequest()
      if (onProgress) {
        xhr.upload.onprogress = (event) => {
          if (event.lengthComputable && event.total > 0) {
            onProgress(Math.floor((event.loaded / event.total) * 100))
          }
        }
        xhr.upload.onload = () => onProgress(null)
      }
      xhr.onload = () => {
        if (xhr.status < 200 || xhr.status >= 300) {
          reject(errorFromResponse(xhr.status, xhr.responseText))
          return
        }
        try {
          resolve(JSON.parse(xhr.responseText) as ResumeWorkspace)
        } catch {
          reject(new ResumeApiError(xhr.status, 'invalid_response', '无法读取上传结果，请刷新简历页面。'))
        }
      }
      xhr.onerror = () => reject(new ResumeApiError(0, 'network_error', '无法连接本地后端服务，请确认 FastAPI 已启动。'))
      xhr.open('POST', apiUrl('/api/resumes/upload'))
      xhr.setRequestHeader('Accept', 'application/json')
      xhr.send(form)
    }),
  extractDraft: (expectedRevision: number, consented: boolean) =>
    requestJson<ResumeWorkspace>('/api/resumes/draft/extract', {
      method: 'POST',
      body: JSON.stringify({ expected_revision: expectedRevision, consented }),
    }),
  updateDraft: (expectedRevision: number, profile: unknown, preferences: unknown) =>
    requestJson<ResumeWorkspace>('/api/resumes/draft', {
      method: 'PATCH',
      body: JSON.stringify({ expected_revision: expectedRevision, profile, preferences }),
    }),
  discardDraft: (expectedRevision: number) =>
    requestJson<ResumeWorkspace>(`/api/resumes/draft?expected_revision=${expectedRevision}`, { method: 'DELETE' }),
  confirmDraft: (expectedRevision: number, acknowledged: boolean) =>
    requestJson<ResumeWorkspace>('/api/resumes/draft/confirm', {
      method: 'POST',
      body: JSON.stringify({ expected_revision: expectedRevision, acknowledged }),
    }),
  listVersions: () => requestJson<ResumeVersionSummary[]>('/api/resumes/versions'),
  getVersion: (versionId: string) =>
    requestJson<ResumeVersionDetail>(`/api/resumes/versions/${encodeURIComponent(versionId)}`),
  getPage: (page: number, revision: number) =>
    requestJson<ResumePage>(
      `/api/resumes/draft/pages/${encodeURIComponent(String(page))}?revision=${encodeURIComponent(String(revision))}`,
    ),
  sourceUrl: (updatedAt: string, revision: number) =>
    `${apiUrl('/api/resumes/draft/source')}?revision=${encodeURIComponent(String(revision))}&updated=${encodeURIComponent(updatedAt)}`,
}
