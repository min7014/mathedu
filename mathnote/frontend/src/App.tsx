import React, { useCallback, useEffect, useRef, useState } from 'react'
import Tesseract from 'tesseract.js'
import {
  analyzeMathNoteLocally,
  fetchServerFallbackHints,
  inferWithOnDeviceMathLlm,
  loadOnDeviceMathLlm,
  type LineHint,
  type OnDeviceLlmStatus,
} from './mathLlmEngine'

type Screen = 'write' | 'list'
type ToolMode = 'text' | 'pen' | 'eraser'
type SaveState = 'idle' | 'pending' | 'saving' | 'error'

interface StrokePoint {
  x: number
  y: number
}

interface Stroke {
  id: string
  points: StrokePoint[]
}

interface NoteSummary {
  id: number
  first_line: string
  created_at: string
  updated_at: string
}

const LINE_HEIGHT = 32
const LOCAL_STORAGE_KEY = 'mathnote_local_notes_v1'
const GEMINI_KEY_STORAGE = 'mathnote_gemini_api_key'
const DEFAULT_UPSTAGE_KEY = ''

function analyzeDrawnShapes(strokes: Stroke[]): LineHint[] {
  const hints: LineHint[] = []
  for (const s of strokes) {
    const pts = s.points
    if (pts.length < 6) continue

    let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity
    let pathLen = 0
    for (let i = 0; i < pts.length; i++) {
      const p = pts[i]
      if (p.x < minX) minX = p.x
      if (p.x > maxX) maxX = p.x
      if (p.y < minY) minY = p.y
      if (p.y > maxY) maxY = p.y
      if (i > 0) {
        pathLen += Math.hypot(p.x - pts[i - 1].x, p.y - pts[i - 1].y)
      }
    }
    const w = maxX - minX
    const h = maxY - minY
    if (Math.max(w, h) < 25 || pathLen < 30) continue

    const lineIndex = Math.max(0, Math.floor(minY / LINE_HEIGHT))
    const startEndDist = Math.hypot(pts[pts.length - 1].x - pts[0].x, pts[pts.length - 1].y - pts[0].y)

    // 1. Straight line
    if (startEndDist / pathLen > 0.92) {
      const dx = pts[pts.length - 1].x - pts[0].x
      const dy = pts[pts.length - 1].y - pts[0].y
      const slopeDesc =
        Math.abs(dy) < 12 ? '수평선(상수함수 y=k 형태)' :
        Math.abs(dx) < 12 ? '수직선(x=k 형태)' :
        (dy / dx < 0 ? '우상향 직선(기울기 > 0)' : '우하향 직선(기울기 < 0)')
      hints.push({
        lineIndex,
        status: 'question',
        hint: `도형 인식: ${slopeDesc}이 그려졌습니다. 일차함수 y = ax + b의 기울기(a)와 y절편(b)을 생각해 보세요.`,
      })
      continue
    }

    // 2. Closed circle / ellipse
    if (startEndDist < Math.max(w, h) * 0.35 && w > 25 && h > 25) {
      const cx = (minX + maxX) / 2
      const cy = (minY + maxY) / 2
      const radii = pts.map((p) => Math.hypot(p.x - cx, p.y - cy))
      const avgR = radii.reduce((a, b) => a + b, 0) / radii.length
      const variance = radii.reduce((a, r) => a + Math.abs(r - avgR), 0) / radii.length
      if (variance / avgR < 0.25) {
        hints.push({
          lineIndex,
          status: 'question',
          hint: '도형 인식: 원이 그려졌습니다. 원의 방정식 (x - a)² + (y - b)² = r²에서 중심과 반지름을 확인해 보세요.',
        })
        continue
      }
    }

    // 3. Parabola-like curve (U or inverted U)
    if (w > 30 && h > 20) {
      const midY = pts[Math.floor(pts.length / 2)].y
      const endAvgY = (pts[0].y + pts[pts.length - 1].y) / 2
      if (midY - endAvgY > h * 0.45) {
        hints.push({
          lineIndex,
          status: 'question',
          hint: '그래프 인식: 아래로 볼록한 포물선(a > 0) 형태입니다. 이차함수 y = ax² + bx + c의 최솟값은 꼭짓점에 있습니다.',
        })
      } else if (endAvgY - midY > h * 0.45) {
        hints.push({
          lineIndex,
          status: 'question',
          hint: '그래프 인식: 위로 볼록한 포물선(a < 0) 형태입니다. 이차함수 y = ax² + bx + c의 최댓값은 꼭짓점에 있습니다.',
        })
      }
    }
  }
  return hints
}

async function recognizeHandwriting(canvas: HTMLCanvasElement): Promise<string> {
  const off = document.createElement('canvas')
  off.width = canvas.width
  off.height = canvas.height
  const ctx = off.getContext('2d')
  if (!ctx) return ''
  ctx.fillStyle = '#ffffff'
  ctx.fillRect(0, 0, off.width, off.height)
  ctx.drawImage(canvas, 0, 0)
  const { data } = await Tesseract.recognize(off, 'eng')
  return (data?.text || '').trim()
}

async function fetchAiHints(content: string, apiKey: string): Promise<LineHint[]> {
  const numbered = content
    .split('\n')
    .map((line, idx) => `${idx}: ${line}`)
    .join('\n')
  const prompt = [
    '당신은 친절하고 정확한 수학 튜터입니다. 아래 번호가 매겨진 수학 노트를 줄 단위로 분석하여 조언이 필요한 줄이나 잘 푼 줄에 짧은 조언을 달아주세요.',
    '반드시 JSON 배열만 출력하세요. 다른 설명은 쓰지 마세요.',
    '형식: [{"lineIndex": 0, "status": "ok"|"check"|"question", "hint": "짧은 한국어 조언"}]',
    '- ok: 정확한 풀이',
    '- check: 계산 실수나 논리 점검 필요',
    '- question: 다음 단계 힌트나 질문',
    '',
    numbered,
  ].join('\n')

  let rawText = '[]'
  if (apiKey.startsWith('http://') || apiKey.startsWith('https://')) {
    const baseUrl = apiKey.replace(/\/+$/, '')
    const res = await fetch(`${baseUrl}/v1/chat/completions`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        messages: [{ role: 'user', content: prompt }],
        temperature: 0.2,
      }),
    })
    if (!res.ok) throw new Error(`HTTP ${res.status}`)
    const data = await res.json()
    rawText = data?.choices?.[0]?.message?.content || '[]'
  } else if (apiKey.startsWith('AQ.')) {
    const res = await fetch('https://generativelanguage.googleapis.com/v1beta/interactions', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'x-goog-api-key': apiKey,
      },
      body: JSON.stringify({
        model: 'gemini-4-hydrogen',
        input: prompt,
      }),
    })
    if (!res.ok) throw new Error(`HTTP ${res.status}`)
    const data = await res.json()
    rawText =
      data?.outputs?.find((o: { type?: string; text?: string }) => typeof o?.text === 'string')?.text ||
      data?.outputs?.[0]?.text ||
      data?.output?.text ||
      data?.text ||
      '[]'
  } else if (apiKey.startsWith('up_')) {
    const res = await fetch('https://api.upstage.ai/v1/chat/completions', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Authorization: `Bearer ${apiKey}`,
      },
      body: JSON.stringify({
        model: 'solar-pro2',
        messages: [{ role: 'user', content: prompt }],
        temperature: 0.2,
      }),
    })
    if (!res.ok) throw new Error(`HTTP ${res.status}`)
    const data = await res.json()
    rawText = data?.choices?.[0]?.message?.content || '[]'
  } else {
    const res = await fetch(
      `https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key=${encodeURIComponent(apiKey)}`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          contents: [{ parts: [{ text: prompt }] }],
          generationConfig: { responseMimeType: 'application/json' },
        }),
      }
    )
    if (!res.ok) throw new Error(`HTTP ${res.status}`)
    const data = await res.json()
    rawText = data?.candidates?.[0]?.content?.parts?.[0]?.text || '[]'
  }

  const cleaned = rawText.replace(/```json\s*|\s*```/g, '').trim()
  const parsed = JSON.parse(cleaned)
  if (!Array.isArray(parsed)) return []
  return parsed.filter(
    (item): item is LineHint =>
      typeof item?.lineIndex === 'number' &&
      typeof item?.hint === 'string' &&
      item.hint.trim().length > 0
  )
}

interface StoredNote {
  id: number
  content: string
  strokes: Stroke[]
  images: Record<string, string>
  created_at: string
  updated_at: string
}

function readLocalNotes(): StoredNote[] {
  try {
    const raw = localStorage.getItem(LOCAL_STORAGE_KEY)
    return raw ? (JSON.parse(raw) as StoredNote[]) : []
  } catch {
    return []
  }
}

function writeLocalNotes(notes: StoredNote[]): void {
  try {
    localStorage.setItem(LOCAL_STORAGE_KEY, JSON.stringify(notes))
  } catch {
    // ignore quota errors
  }
}

function extractFirstLine(content: string, strokes: Stroke[], images: Record<string, string>): string {
  for (const rawLine of content.split('\n')) {
    const cleaned = rawLine.replace(/\[\[img:[^\]]+\]\]/g, '').trim()
    if (cleaned) return cleaned.slice(0, 80)
  }
  if (Object.keys(images).length > 0) return '이미지 노트'
  if (strokes.length > 0) return '손글씨 노트'
  return '빈 노트'
}

function formatDate(iso: string): string {
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  const m = d.getMonth() + 1
  const day = d.getDate()
  const hh = String(d.getHours()).padStart(2, '0')
  const mm = String(d.getMinutes()).padStart(2, '0')
  return `${m}월 ${day}일 ${hh}:${mm}`
}

export function App() {
  const [screen, setScreen] = useState<Screen>('write')
  const [noteId, setNoteId] = useState<number | null>(null)
  const [content, setContent] = useState<string>('')
  const [strokes, setStrokes] = useState<Stroke[]>([])
  const [images, setImages] = useState<Record<string, string>>({})
  const [saveState, setSaveState] = useState<SaveState>('idle')
  const [toolMode, setToolMode] = useState<ToolMode>('text')

  const [notesList, setNotesList] = useState<NoteSummary[]>([])
  const [hints, setHints] = useState<LineHint[]>([])
  const [showHintIcons, setShowHintIcons] = useState<boolean>(false)
  const [openHintLine, setOpenHintLine] = useState<number | null>(null)
  const [aiStatus, setAiStatus] = useState<'idle' | 'analyzing' | 'ok' | 'error'>('idle')
  const [aiStatusMsg, setAiStatusMsg] = useState<string>('')
  const [onDeviceLlmEnabled, setOnDeviceLlmEnabled] = useState<boolean>(false)
  const [onDeviceLlmStatus, setOnDeviceLlmStatus] = useState<OnDeviceLlmStatus>('idle')
  const [geminiKey, setGeminiKey] = useState<string>(() => {
    try {
      return localStorage.getItem(GEMINI_KEY_STORAGE) || DEFAULT_UPSTAGE_KEY
    } catch {
      return DEFAULT_UPSTAGE_KEY
    }
  })
  const [pasteError, setPasteError] = useState<string>('')

  const textareaRef = useRef<HTMLTextAreaElement | null>(null)
  const canvasRef = useRef<HTMLCanvasElement | null>(null)
  const paperRef = useRef<HTMLDivElement | null>(null)

  const isDrawingRef = useRef(false)
  const activeStrokeRef = useRef<Stroke | null>(null)
  const saveTimerRef = useRef<number | null>(null)
  const hintTimerRef = useRef<number | null>(null)

  const isNoteEmpty =
    content.trim() === '' && strokes.length === 0 && Object.keys(images).length === 0

  const persistNote = useCallback(
    async (
      targetId: number | null,
      nextContent: string,
      nextStrokes: Stroke[],
      nextImages: Record<string, string>,
    ): Promise<number | null> => {
      const empty =
        nextContent.trim() === '' &&
        nextStrokes.length === 0 &&
        Object.keys(nextImages).length === 0

      if (targetId === null && empty) {
        setSaveState('idle')
        return null
      }

      setSaveState('saving')
      try {
        if (targetId === null) {
          const res = await fetch('/api/notes', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              content: nextContent,
              strokes: nextStrokes,
              images: nextImages,
            }),
          })
          if (!res.ok) throw new Error('save failed')
          const data = await res.json()
          setNoteId(data.id)
          setSaveState('idle')
          return data.id
        } else {
          const res = await fetch(`/api/notes/${targetId}`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              content: nextContent,
              strokes: nextStrokes,
              images: nextImages,
            }),
          })
          if (!res.ok) throw new Error('update failed')
          const data = await res.json()
          if (data.deleted) {
            setNoteId(null)
          }
          setSaveState('idle')
          return data.deleted ? null : targetId
        }
      } catch {
        // Fallback to localStorage when backend API is unavailable (e.g., GitHub Pages / offline PWA)
        const now = new Date().toISOString()
        const local = readLocalNotes()
        if (targetId === null) {
          const newId = Date.now()
          local.unshift({
            id: newId,
            content: nextContent,
            strokes: nextStrokes,
            images: nextImages,
            created_at: now,
            updated_at: now,
          })
          writeLocalNotes(local)
          setNoteId(newId)
          setSaveState('idle')
          return newId
        } else {
          const idx = local.findIndex((n) => n.id === targetId)
          if (empty) {
            if (idx !== -1) local.splice(idx, 1)
            writeLocalNotes(local)
            setNoteId(null)
            setSaveState('idle')
            return null
          }
          if (idx !== -1) {
            local[idx] = {
              ...local[idx],
              content: nextContent,
              strokes: nextStrokes,
              images: nextImages,
              updated_at: now,
            }
          } else {
            local.unshift({
              id: targetId,
              content: nextContent,
              strokes: nextStrokes,
              images: nextImages,
              created_at: now,
              updated_at: now,
            })
          }
          writeLocalNotes(local)
          setSaveState('idle')
          return targetId
        }
      }
    },
    [],
  )

  const scheduleSave = useCallback(
    (
      nextId: number | null,
      nextContent: string,
      nextStrokes: Stroke[],
      nextImages: Record<string, string>,
    ) => {
      if (saveTimerRef.current) window.clearTimeout(saveTimerRef.current)
      setSaveState('pending')
      saveTimerRef.current = window.setTimeout(() => {
        void persistNote(nextId, nextContent, nextStrokes, nextImages)
      }, 750)
    },
    [persistNote],
  )

  // Auto-resize textarea to match lined paper
  useEffect(() => {
    const el = textareaRef.current
    if (!el) return
    el.style.height = 'auto'
    el.style.height = `${Math.max(el.scrollHeight, window.innerHeight - 140)}px`
  }, [content, screen])

  // Real-time AI hint generation (1s after typing stops)
  useEffect(() => {
    if (hintTimerRef.current) window.clearTimeout(hintTimerRef.current)
    setOpenHintLine(null)
    if (content.trim() === '' && strokes.length === 0) {
      setHints([])
      setAiStatus('idle')
      setAiStatusMsg('')
      return
    }
    hintTimerRef.current = window.setTimeout(async () => {
      setAiStatus('analyzing')
      setAiStatusMsg(strokes.length > 0 && content.trim() === '' ? '필기인식중...' : '분석중...')
      let effectiveContent = content
      if (strokes.length > 0 && canvasRef.current) {
        try {
          const ocrText = await recognizeHandwriting(canvasRef.current)
          if (ocrText) {
            effectiveContent = effectiveContent.trim()
              ? `${effectiveContent}\n${ocrText}`
              : ocrText
          }
        } catch {
          // ignore OCR error and continue with typed content
        }
      }
      if (!effectiveContent.trim()) {
        setHints([])
        setAiStatus('ok')
        setAiStatusMsg('자체AI(0)')
        return
      }
      try {
        const res = await fetch('/api/ai-hints', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ content: effectiveContent }),
        })
        if (res.ok) {
          const data = await res.json()
          const nextHints: LineHint[] = data.hints || []
          setHints(nextHints)
          if (nextHints.length > 0) setShowHintIcons(true)
          setAiStatus('ok')
          setAiStatusMsg(`로컬(${nextHints.length})`)
          return
        }
      } catch {
        // fallback to direct AI API below
      }
      if (!geminiKey.trim()) {
        const shapeHints = analyzeDrawnShapes(strokes)
        if (onDeviceLlmEnabled && onDeviceLlmStatus === 'ready') {
          const llmHints = await inferWithOnDeviceMathLlm(effectiveContent)
          if (llmHints && llmHints.length > 0) {
            const combined = [...llmHints, ...shapeHints]
            setHints(combined)
            setShowHintIcons(true)
            setAiStatus('ok')
            setAiStatusMsg(`범용LLM(${combined.length})`)
            return
          }
        }
        const localHints = [...analyzeMathNoteLocally(effectiveContent), ...shapeHints]
        const serverExtra = await fetchServerFallbackHints(effectiveContent, localHints)
        const merged = [...localHints, ...serverExtra]
        setHints(merged)
        if (merged.length > 0) setShowHintIcons(true)
        setAiStatus('ok')
        setAiStatusMsg(
          serverExtra.length > 0
            ? `자체LLM(${localHints.length})+서버(${serverExtra.length})`
            : `자체LLM(${localHints.length})`,
        )
        return
      }
      try {
        const nextHints = await fetchAiHints(effectiveContent, geminiKey.trim())
        setHints(nextHints)
        if (nextHints.length > 0) setShowHintIcons(true)
        setAiStatus('ok')
        setAiStatusMsg(`연결됨(${nextHints.length})`)
      } catch {
        const shapeHints = analyzeDrawnShapes(strokes)
        const localHints = [...analyzeMathNoteLocally(effectiveContent), ...shapeHints]
        setHints(localHints)
        if (localHints.length > 0) setShowHintIcons(true)
        setAiStatus('ok')
        setAiStatusMsg(`자체LLM(${localHints.length})`)
      }
    }, 1200)
    return () => {
      if (hintTimerRef.current) window.clearTimeout(hintTimerRef.current)
    }
  }, [content, strokes, geminiKey, onDeviceLlmEnabled, onDeviceLlmStatus])

  // Render handwriting strokes on canvas
  const redrawCanvas = useCallback((strokeList: Stroke[]) => {
    const canvas = canvasRef.current
    const paper = paperRef.current
    if (!canvas || !paper) return
    const rect = paper.getBoundingClientRect()
    if (canvas.width !== Math.floor(rect.width) || canvas.height !== Math.floor(rect.height)) {
      canvas.width = Math.floor(rect.width)
      canvas.height = Math.floor(rect.height)
    }
    const ctx = canvas.getContext('2d')
    if (!ctx) return
    ctx.clearRect(0, 0, canvas.width, canvas.height)
    ctx.strokeStyle = '#1f2937'
    ctx.lineWidth = 2.2
    ctx.lineCap = 'round'
    ctx.lineJoin = 'round'

    for (const s of strokeList) {
      if (s.points.length < 2) continue
      ctx.beginPath()
      ctx.moveTo(s.points[0].x, s.points[0].y)
      for (let i = 1; i < s.points.length; i++) {
        ctx.lineTo(s.points[i].x, s.points[i].y)
      }
      ctx.stroke()
    }
  }, [])

  useEffect(() => {
    if (screen === 'write') {
      redrawCanvas(strokes)
    }
  }, [strokes, content, images, screen, redrawCanvas])

  const getCanvasPoint = (e: React.PointerEvent<HTMLCanvasElement>): StrokePoint => {
    const rect = e.currentTarget.getBoundingClientRect()
    return { x: e.clientX - rect.left, y: e.clientY - rect.top }
  }

  const eraseAtPoint = (pt: StrokePoint) => {
    const threshold = 16
    setStrokes((prev) => {
      const filtered = prev.filter(
        (s) => !s.points.some((p) => Math.hypot(p.x - pt.x, p.y - pt.y) < threshold),
      )
      if (filtered.length !== prev.length) {
        scheduleSave(noteId, content, filtered, images)
      }
      return filtered
    })
  }

  const handlePointerDown = (e: React.PointerEvent<HTMLCanvasElement>) => {
    if (toolMode === 'text') return
    e.currentTarget.setPointerCapture(e.pointerId)
    const pt = getCanvasPoint(e)
    isDrawingRef.current = true
    if (toolMode === 'pen') {
      const newStroke: Stroke = { id: `${Date.now()}-${Math.random()}`, points: [pt] }
      activeStrokeRef.current = newStroke
      const ctx = canvasRef.current?.getContext('2d')
      if (ctx) {
        ctx.strokeStyle = '#1f2937'
        ctx.lineWidth = 2.2
        ctx.lineCap = 'round'
        ctx.lineJoin = 'round'
        ctx.beginPath()
        ctx.moveTo(pt.x, pt.y)
      }
    } else if (toolMode === 'eraser') {
      eraseAtPoint(pt)
    }
  }

  const handlePointerMove = (e: React.PointerEvent<HTMLCanvasElement>) => {
    if (!isDrawingRef.current) return
    const pt = getCanvasPoint(e)
    if (toolMode === 'pen' && activeStrokeRef.current) {
      const pts = activeStrokeRef.current.points
      const prevPt = pts[pts.length - 1]
      pts.push(pt)
      const ctx = canvasRef.current?.getContext('2d')
      if (ctx && prevPt) {
        ctx.beginPath()
        ctx.moveTo(prevPt.x, prevPt.y)
        ctx.lineTo(pt.x, pt.y)
        ctx.stroke()
      }
    } else if (toolMode === 'eraser') {
      eraseAtPoint(pt)
    }
  }

  const handlePointerUp = () => {
    if (!isDrawingRef.current) return
    isDrawingRef.current = false
    if (toolMode === 'pen' && activeStrokeRef.current) {
      const finished = activeStrokeRef.current
      activeStrokeRef.current = null
      const nextStrokes = [...strokes, finished]
      setStrokes(nextStrokes)
      scheduleSave(noteId, content, nextStrokes, images)
    }
  }

  const handlePaste = (e: React.ClipboardEvent<HTMLTextAreaElement>) => {
    const items = e.clipboardData?.items
    if (!items) return
    for (const item of Array.from(items)) {
      if (item.type.startsWith('image/')) {
        e.preventDefault()
        const file = item.getAsFile()
        if (!file) {
          setPasteError('이미지를 불러올 수 없어요.')
          return
        }
        const reader = new FileReader()
        reader.onload = () => {
          const dataUrl = typeof reader.result === 'string' ? reader.result : ''
          if (!dataUrl) return
          const imgId = `img_${Date.now()}`
          const nextImages = { ...images, [imgId]: dataUrl }
          setImages(nextImages)
          setPasteError('')
          scheduleSave(noteId, content, strokes, nextImages)
        }
        reader.readAsDataURL(file)
        return
      }
    }
  }

  const handleRemoveImage = (imgId: string) => {
    const nextImages = { ...images }
    delete nextImages[imgId]
    setImages(nextImages)
    scheduleSave(noteId, content, strokes, nextImages)
  }

  const openPastNotes = async () => {
    if (saveTimerRef.current) {
      window.clearTimeout(saveTimerRef.current)
      saveTimerRef.current = null
    }
    if (saveState === 'pending' || !isNoteEmpty) {
      await persistNote(noteId, content, strokes, images)
    }
    try {
      const res = await fetch('/api/notes')
      if (res.ok) {
        setNotesList(await res.json())
        setScreen('list')
        return
      }
    } catch {
      // fallback below
    }
    const local = readLocalNotes()
      .filter((n) => n.content.trim() !== '' || n.strokes.length > 0 || Object.keys(n.images).length > 0)
      .sort((a, b) => b.updated_at.localeCompare(a.updated_at))
      .map((n) => ({
        id: n.id,
        first_line: extractFirstLine(n.content, n.strokes, n.images),
        created_at: n.created_at,
        updated_at: n.updated_at,
      }))
    setNotesList(local)
    setScreen('list')
  }

  const startNewNote = () => {
    setNoteId(null)
    setContent('')
    setStrokes([])
    setImages({})
    setHints([])
    setShowHintIcons(false)
    setOpenHintLine(null)
    setSaveState('idle')
    setToolMode('text')
    setScreen('write')
  }

  const openExistingNote = async (id: number) => {
    try {
      const res = await fetch(`/api/notes/${id}`)
      if (res.ok) {
        const data = await res.json()
        setNoteId(data.id)
        setContent(data.content || '')
        setStrokes(data.strokes || [])
        setImages(data.images || {})
        setShowHintIcons(false)
        setOpenHintLine(null)
        setSaveState('idle')
        setToolMode('text')
        setScreen('write')
        return
      }
    } catch {
      // fallback below
    }
    const found = readLocalNotes().find((n) => n.id === id)
    if (!found) return
    setNoteId(found.id)
    setContent(found.content || '')
    setStrokes(found.strokes || [])
    setImages(found.images || {})
    setShowHintIcons(false)
    setOpenHintLine(null)
    setSaveState('idle')
    setToolMode('text')
    setScreen('write')
  }

  return (
    <div className="app-shell">
      <header className="topbar">
        <div className="brand-wrap">
          <span className="brand-icon">▤</span>
          <span className="brand">수학노트 202701022018</span>
          {aiStatus !== 'idle' && (
            <span
              className="save-indicator"
              style={{
                marginLeft: '8px',
                color: aiStatus === 'error' ? '#c0392b' : aiStatus === 'ok' ? '#2e7d32' : '#666',
              }}
            >
              AI: {aiStatusMsg}
            </span>
          )}
        </div>
        {screen === 'write' ? (
          <div className="topbar-actions">
            <button
              type="button"
              className={`btn btn-icon ${showHintIcons ? 'active' : ''}`}
              disabled={content.trim() === ''}
              title="힌트 표시"
              aria-label="힌트 표시"
              onClick={() => {
                setShowHintIcons((v) => !v)
                setOpenHintLine(null)
              }}
            >
              💡
            </button>
            <button
              type="button"
              className={`btn btn-icon ${onDeviceLlmEnabled ? 'active' : ''}`}
              title="온디바이스 수학 범용 LLM 켜기/끄기"
              aria-label="온디바이스 수학 범용 LLM 켜기/끄기"
              onClick={async () => {
                if (onDeviceLlmEnabled) {
                  setOnDeviceLlmEnabled(false)
                  return
                }
                setOnDeviceLlmEnabled(true)
                if (onDeviceLlmStatus !== 'ready') {
                  setOnDeviceLlmStatus('loading')
                  setAiStatus('analyzing')
                  setAiStatusMsg('범용LLM 로딩중...')
                  const ok = await loadOnDeviceMathLlm((msg) => setAiStatusMsg(msg))
                  setOnDeviceLlmStatus(ok ? 'ready' : 'error')
                  setAiStatus(ok ? 'ok' : 'error')
                  setAiStatusMsg(ok ? '범용LLM 준비됨' : '범용LLM 로드실패(자체LLM 사용)')
                }
              }}
            >
              <svg
                width="18"
                height="18"
                viewBox="0 0 24 24"
                fill="none"
                stroke={onDeviceLlmEnabled ? '#15803d' : '#2e7d32'}
                strokeWidth="2"
                strokeLinecap="round"
                strokeLinejoin="round"
                aria-hidden="true"
                style={{ display: 'block' }}
              >
                <path d="M9.5 2A2.5 2.5 0 0 1 12 4.5v15a2.5 2.5 0 0 1-4.96.44 2.5 2.5 0 0 1-2.96-3.08 3 3 0 0 1-.34-5.58 2.5 2.5 0 0 1 1.32-4.24 2.5 2.5 0 0 1 1.98-3A2.5 2.5 0 0 1 9.5 2Z" />
                <path d="M14.5 2A2.5 2.5 0 0 0 12 4.5v15a2.5 2.5 0 0 0 4.96.44 2.5 2.5 0 0 0 2.96-3.08 3 3 0 0 0 .34-5.58 2.5 2.5 0 0 0-1.32-4.24 2.5 2.5 0 0 0-1.98-3A2.5 2.5 0 0 0 14.5 2Z" />
              </svg>
            </button>
            <button
              type="button"
              className={`btn btn-icon ${geminiKey ? 'active' : ''}`}
              title="AI 키 / PC 서버 주소 설정"
              aria-label="AI 키 / PC 서버 주소 설정"
              onClick={() => {
                const next = window.prompt(
                  'Gemini/Upstage API 키 또는 PC AI 서버 주소(https://...)를 입력하세요:',
                  geminiKey
                )
                if (next !== null) {
                  const trimmed = next.trim()
                  setGeminiKey(trimmed)
                  try {
                    if (trimmed) localStorage.setItem(GEMINI_KEY_STORAGE, trimmed)
                    else localStorage.removeItem(GEMINI_KEY_STORAGE)
                  } catch {
                    // ignore storage errors
                  }
                }
              }}
            >
              🔑
            </button>
            <button type="button" className="btn" onClick={openPastNotes}>
              🗂 지난 노트
            </button>
          </div>
        ) : (
          <div className="topbar-actions">
            <button type="button" className="btn" onClick={startNewNote}>
              새 노트
            </button>
          </div>
        )}
      </header>

      {saveState === 'error' && screen === 'write' && (
        <div className="save-banner">
          <span>저장에 실패했어요. 작성 내용은 그대로 유지됩니다.</span>
          <button
            type="button"
            className="btn btn-outline"
            onClick={() => void persistNote(noteId, content, strokes, images)}
          >
            다시 저장
          </button>
        </div>
      )}

      {pasteError && screen === 'write' && (
        <div className="save-banner">
          <span>{pasteError}</span>
        </div>
      )}

      {screen === 'write' ? (
        <main className="notebook-frame">
          <div className="notebook-spine" aria-hidden="true" />
          <div
            className="notebook-page"
            onClick={() => {
              if (toolMode === 'text') textareaRef.current?.focus()
            }}
          >
            <div className="bookmark-ribbon" aria-hidden="true" />
            <div
              className="tool-pill"
              role="group"
              aria-label="쓰기 도구"
              onClick={(e) => e.stopPropagation()}
            >
              <button
                type="button"
                className={`btn-tool ${toolMode === 'text' ? 'active' : ''}`}
                onClick={() => setToolMode('text')}
              >
                T 글쓰기
              </button>
              <button
                type="button"
                className={`btn-tool ${toolMode === 'pen' ? 'active' : ''}`}
                onClick={() => setToolMode('pen')}
              >
                ✏️ 펜
              </button>
              <button
                type="button"
                className={`btn-tool ${toolMode === 'eraser' ? 'active' : ''}`}
                onClick={() => setToolMode('eraser')}
              >
                🧹 지우개
              </button>
            </div>

            {showHintIcons && (
              <div className="hint-margin-layer">
                {hints.map((h) => (
                  <React.Fragment key={h.lineIndex}>
                    <button
                      type="button"
                      className="hint-bulb-btn"
                      style={{ top: `${h.lineIndex * LINE_HEIGHT + 3}px` }}
                      aria-label={`${h.lineIndex + 1}번째 줄 힌트`}
                      onClick={(e) => {
                        e.stopPropagation()
                        setOpenHintLine((prev) => (prev === h.lineIndex ? null : h.lineIndex))
                      }}
                    >
                      💡
                    </button>
                    {openHintLine === h.lineIndex && (
                      <div
                        className="hint-popover"
                        style={{ top: `${h.lineIndex * LINE_HEIGHT + 32}px` }}
                        onClick={(e) => e.stopPropagation()}
                      >
                        <div>{h.hint}</div>
                        {h.quad && (() => {
                          const { a, b, c, vx, vy, roots } = h.quad
                          const W = 200
                          const H = 120
                          const span = Math.max(
                            3,
                            ...roots.map((r) => Math.abs(r - vx) * 1.6),
                            Math.abs(vx) * 1.2 + 2
                          )
                          const xMin = vx - span
                          const xMax = vx + span
                          const ys: number[] = [0, vy]
                          for (let k = 0; k <= 24; k++) {
                            const x = xMin + ((xMax - xMin) * k) / 24
                            ys.push(a * x * x + b * x + c)
                          }
                          const yMin = Math.min(...ys) - 1
                          const yMax = Math.max(...ys) + 1
                          const toPx = (x: number) => ((x - xMin) / (xMax - xMin)) * (W - 20) + 10
                          const toPy = (y: number) => H - 10 - ((y - yMin) / (yMax - yMin)) * (H - 20)
                          const pts = Array.from({ length: 41 }, (_, k) => {
                            const x = xMin + ((xMax - xMin) * k) / 40
                            const y = a * x * x + b * x + c
                            return `${toPx(x).toFixed(1)},${toPy(y).toFixed(1)}`
                          }).join(' ')
                          const xAxisY = toPy(0)
                          const yAxisX = toPx(0)
                          return (
                            <svg
                              width={W}
                              height={H}
                              viewBox={`0 0 ${W} ${H}`}
                              style={{ display: 'block', marginTop: '8px', background: '#fafaf5', borderRadius: '6px', border: '1px solid #e0e0d5' }}
                            >
                              <line x1={6} y1={xAxisY} x2={W - 6} y2={xAxisY} stroke="#999" strokeWidth="1" />
                              {yAxisX >= 6 && yAxisX <= W - 6 && (
                                <line x1={yAxisX} y1={6} x2={yAxisX} y2={H - 6} stroke="#ccc" strokeWidth="1" strokeDasharray="3,2" />
                              )}
                              <polyline fill="none" stroke="#384e3d" strokeWidth="2" points={pts} />
                              <circle cx={toPx(vx)} cy={toPy(vy)} r="3.5" fill="#d97706" />
                              {roots.map((r, idx) => (
                                <circle key={idx} cx={toPx(r)} cy={xAxisY} r="3.5" fill="#dc2626" />
                              ))}
                            </svg>
                          )
                        })()}
                      </div>
                    )}
                  </React.Fragment>
                ))}
              </div>
            )}

            <div className="lined-paper" ref={paperRef}>
              <textarea
                ref={textareaRef}
                className="note-textarea"
                value={content}
                onChange={(e) => {
                  const next = e.target.value
                  setContent(next)
                  scheduleSave(noteId, next, strokes, images)
                }}
                onPaste={handlePaste}
                spellCheck={false}
              />
              <canvas
                ref={canvasRef}
                className={`stroke-canvas ${
                  toolMode === 'text'
                    ? 'passthrough'
                    : toolMode === 'pen'
                      ? 'pen-mode'
                      : 'eraser-mode'
                }`}
                onPointerDown={handlePointerDown}
                onPointerMove={handlePointerMove}
                onPointerUp={handlePointerUp}
                onPointerCancel={handlePointerUp}
              />
            </div>

            {Object.keys(images).length > 0 && (
              <div className="pasted-images-strip" onClick={(e) => e.stopPropagation()}>
                {Object.entries(images).map(([imgId, src]) => (
                  <div key={imgId} className="pasted-image-card">
                    <img src={src} alt="붙여넣은 이미지" />
                    <button
                      type="button"
                      className="pasted-image-del"
                      aria-label="이미지 삭제"
                      onClick={() => handleRemoveImage(imgId)}
                    >
                      ×
                    </button>
                  </div>
                ))}
              </div>
            )}

            <div className="page-footer">— 01 —</div>
          </div>
        </main>
      ) : (
        <main className="past-list-container">
          {notesList.length === 0 ? (
            <p className="empty-state">아직 저장된 노트가 없어요</p>
          ) : (
            <ul className="note-list">
              {notesList.map((n) => (
                <li key={n.id}>
                  <button
                    type="button"
                    className="note-list-item"
                    onClick={() => void openExistingNote(n.id)}
                  >
                    <span className="note-first-line">{n.first_line}</span>
                    <span className="note-date">{formatDate(n.updated_at)}</span>
                  </button>
                </li>
              ))}
            </ul>
          )}
        </main>
      )}
    </div>
  )
}

export default App
