export interface QuadGraphData {
  a: number
  b: number
  c: number
  vx: number
  vy: number
  roots: number[]
}

export interface LineHint {
  lineIndex: number
  status: 'ok' | 'check' | 'question'
  hint: string
  quad?: QuadGraphData
}

export type OnDeviceLlmStatus = 'idle' | 'loading' | 'ready' | 'error'

type TextGenerator = (
  prompt: string,
  options?: Record<string, unknown>,
) => Promise<Array<{ generated_text?: string }>>

let cachedGenerator: TextGenerator | null = null
let loadingPromise: Promise<TextGenerator | null> | null = null

const ON_DEVICE_MODEL_ID = 'onnx-community/Qwen2.5-0.5B-Instruct'

/**
 * 브라우저 내장 온디바이스 범용 LLM(@huggingface/transformers)을 동적으로 로드합니다.
 * 정적 번들 크기를 늘리지 않고, 사용자가 활성화했을 때만 브라우저 캐시에 모델을 받아 실행합니다.
 */
export async function loadOnDeviceMathLlm(
  onProgress?: (msg: string) => void,
): Promise<boolean> {
  if (cachedGenerator) return true
  if (loadingPromise) {
    const res = await loadingPromise
    return res !== null
  }

  loadingPromise = (async () => {
    try {
      onProgress?.('범용LLM 로딩중...')
      const transformersUrl =
        'https://cdn.jsdelivr.net/npm/@huggingface/transformers@3.4.0'
      const mod = (await import(/* @vite-ignore */ transformersUrl)) as {
        pipeline: (
          task: string,
          model: string,
          opts?: Record<string, unknown>,
        ) => Promise<TextGenerator>
      }
      const hasWebGpu =
        typeof navigator !== 'undefined' && 'gpu' in navigator
      const generator = await mod.pipeline('text-generation', ON_DEVICE_MODEL_ID, {
        dtype: 'q4',
        device: hasWebGpu ? 'webgpu' : 'wasm',
      })
      cachedGenerator = generator
      return generator
    } catch {
      return null
    } finally {
      loadingPromise = null
    }
  })()

  const res = await loadingPromise
  return res !== null
}

/**
 * 온디바이스 LLM을 사용해 수학 노트 전체를 줄 단위로 추론합니다.
 */
export async function inferWithOnDeviceMathLlm(
  content: string,
): Promise<LineHint[] | null> {
  if (!cachedGenerator) return null
  const numbered = content
    .split('\n')
    .map((line, idx) => `${idx}: ${line}`)
    .join('\n')

  const prompt = [
    '<|im_start|>system',
    'You are a concise Korean math tutor. Analyze the numbered math note lines and output ONLY a JSON array: [{"lineIndex":0,"status":"ok"|"check"|"question","hint":"short Korean hint"}].<|im_end|>',
    '<|im_start|>user',
    numbered,
    '<|im_end|>',
    '<|im_start|>assistant',
    '[',
  ].join('\n')

  try {
    const out = await cachedGenerator(prompt, {
      max_new_tokens: 220,
      temperature: 0.1,
      do_sample: false,
      return_full_text: false,
    })
    const raw = '[' + (out?.[0]?.generated_text ?? '')
    const match = raw.match(/\[[\s\S]*\]/)
    if (!match) return null
    const parsed = JSON.parse(match[0])
    if (!Array.isArray(parsed)) return null
    return parsed.filter(
      (item): item is LineHint =>
        typeof item?.lineIndex === 'number' &&
        typeof item?.hint === 'string' &&
        item.hint.trim().length > 0,
    )
  } catch {
    return null
  }
}

export function safeEvalArithmetic(expr: string): number | null {
  const cleaned = expr
    .replace(/\s+/g, '')
    .replace(/×/g, '*')
    .replace(/÷/g, '/')
    .replace(/−/g, '-')
    .replace(/\^/g, '**')
  if (!/^[0-9+\-*/().]+$/.test(cleaned) || cleaned.length === 0) return null
  try {
    const val = Function(`"use strict"; return (${cleaned})`)()
    return typeof val === 'number' && Number.isFinite(val)
      ? Math.round(val * 1e9) / 1e9
      : null
  } catch {
    return null
  }
}

function fmtNum(n: number): string {
  return String(Math.round(n * 10000) / 10000)
}

function parseLinearSide(expr: string): [number, number] | null {
  const withSigns = expr.replace(/\s+/g, '').replace(/−/g, '-').replace(/-/g, '+-')
  const terms = withSigns.split('+').filter(Boolean)
  let a = 0
  let b = 0
  for (const t of terms) {
    if (t.endsWith('x')) {
      const coeff = t.slice(0, -1)
      a += coeff === '' || coeff === '+' ? 1 : coeff === '-' ? -1 : Number(coeff)
    } else {
      b += Number(t)
    }
    if (Number.isNaN(a) || Number.isNaN(b)) return null
  }
  return [a, b]
}

function solveLinearEquation(line: string): string | null {
  const normalized = line.replace(/\s+/g, '').replace(/−/g, '-')
  if (!normalized.includes('=') || normalized.includes('x^2') || normalized.includes('x²')) {
    return null
  }
  if (!/x/.test(normalized) || /[a-wyzA-WYZ]/.test(normalized)) return null
  const sides = normalized.split('=')
  if (sides.length !== 2 || !sides[0] || !sides[1]) return null

  const left = parseLinearSide(sides[0])
  const right = parseLinearSide(sides[1])
  if (!left || !right) return null

  const a = left[0] - right[0]
  const b = right[1] - left[1]
  if (Math.abs(a) < 1e-12) {
    return Math.abs(b) < 1e-12
      ? '항등식입니다: 모든 실수 x에 대해 성립합니다.'
      : '해가 없는 방정식(불능)입니다.'
  }
  const x = b / a
  return `일차방정식 해: x = ${fmtNum(x)} (x항을 좌변, 상수항을 우변으로 이항하면 ${fmtNum(a)}x = ${fmtNum(b)})`
}

function solveLinearInequality(line: string): string | null {
  const m = line.replace(/\s+/g, '').replace(/−/g, '-').match(/^(.+?)(<=|>=|<|>|≤|≥)(.+)$/)
  if (!m) return null
  const [, lhs, rawOp, rhs] = m
  if (!/x/.test(lhs + rhs) || /x\^2|x²/.test(lhs + rhs)) return null
  const left = parseLinearSide(lhs)
  const right = parseLinearSide(rhs)
  if (!left || !right) return null

  const opMap: Record<string, string> = { '≤': '<=', '≥': '>=' }
  let op = opMap[rawOp] || rawOp
  const a = left[0] - right[0]
  const b = right[1] - left[1]
  if (Math.abs(a) < 1e-12) return null

  if (a < 0) {
    if (op === '<') op = '>'
    else if (op === '>') op = '<'
    else if (op === '<=') op = '>='
    else if (op === '>=') op = '<='
  }
  const bound = b / a
  return `일차부등식 해: x ${op} ${fmtNum(bound)}${a < 0 ? ' (음수로 나누어 부등호 방향이 바뀝니다)' : ''}`
}

export function solveQuadraticEquation(
  line: string,
): { hint: string; quad: QuadGraphData } | null {
  const normalized = line
    .replace(/\s+/g, '')
    .replace(/²/g, '^2')
    .replace(/−/g, '-')
  if (!normalized.includes('=') || !normalized.includes('x^2')) return null
  const sides = normalized.split('=')
  if (sides.length !== 2 || !sides[0] || !sides[1]) return null

  const parseSide = (expr: string): [number, number, number] | null => {
    const withSigns = expr.replace(/-/g, '+-')
    const terms = withSigns.split('+').filter(Boolean)
    let a = 0
    let b = 0
    let c = 0
    for (const t of terms) {
      if (t.endsWith('x^2')) {
        const coeff = t.slice(0, -3)
        a += coeff === '' || coeff === '+' ? 1 : coeff === '-' ? -1 : Number(coeff)
      } else if (t.endsWith('x')) {
        const coeff = t.slice(0, -1)
        b += coeff === '' || coeff === '+' ? 1 : coeff === '-' ? -1 : Number(coeff)
      } else {
        c += Number(t)
      }
      if (Number.isNaN(a) || Number.isNaN(b) || Number.isNaN(c)) return null
    }
    return [a, b, c]
  }

  const left = parseSide(sides[0])
  const right = parseSide(sides[1])
  if (!left || !right) return null

  const a = left[0] - right[0]
  const b = left[1] - right[1]
  const c = left[2] - right[2]
  if (Math.abs(a) < 1e-12) return null

  const D = b * b - 4 * a * c
  const vx = -b / (2 * a)
  const vy = a * vx * vx + b * vx + c
  const shape = a > 0 ? '아래로 볼록' : '위로 볼록'
  const funcIntro = `이차함수 y=${fmtNum(a)}x²${b >= 0 ? '+' : ''}${fmtNum(b)}x${c >= 0 ? '+' : ''}${fmtNum(c)} (${shape}, 꼭짓점 (${fmtNum(vx)}, ${fmtNum(vy)}))`

  const quad: QuadGraphData = { a, b, c, vx, vy, roots: [] }

  if (D > 1e-12) {
    const r1 = (-b + Math.sqrt(D)) / (2 * a)
    const r2 = (-b - Math.sqrt(D)) / (2 * a)
    quad.roots = [r1, r2]
    return {
      hint: `해: x = ${fmtNum(r1)}, ${fmtNum(r2)} (D=${fmtNum(D)}>0) | ${funcIntro} 그래프가 x축과 두 점(${fmtNum(r1)}, ${fmtNum(r2)})에서 만납니다.`,
      quad,
    }
  } else if (Math.abs(D) <= 1e-12) {
    const r = -b / (2 * a)
    quad.roots = [r]
    return {
      hint: `중근: x = ${fmtNum(r)} (D=0) | ${funcIntro} 그래프가 x축에 한 점(${fmtNum(r)}, 0)에서 접합니다.`,
      quad,
    }
  } else {
    const real = -b / (2 * a)
    const imag = Math.sqrt(-D) / Math.abs(2 * a)
    const realStr = Math.abs(real) < 1e-12 ? '' : `${fmtNum(real)} `
    const sign = realStr ? '± ' : '±'
    return {
      hint: `허근: x = ${realStr}${sign}${fmtNum(imag)}i (D=${fmtNum(D)}<0) | ${funcIntro} 그래프가 x축과 만나지 않아 실근이 없습니다.`,
      quad,
    }
  }
}

function solvePolynomialCalculus(line: string): string | null {
  const derivMatch = line.match(/^(?:미분|d\/dx)\s*(.+)$/)
  const integMatch = line.match(/^(?:적분|∫)\s*(.+?)(?:\s*dx)?$/)
  const target = (derivMatch?.[1] || integMatch?.[1] || '').replace(/\s+/g, '').replace(/²/g, '^2').replace(/³/g, '^3').replace(/−/g, '-')
  if (!target) return null

  const terms = target.replace(/-/g, '+-').split('+').filter(Boolean)
  const outTerms: string[] = []

  for (const t of terms) {
    const m = t.match(/^([+-]?\d*(?:\.\d+)?)x(?:\^(\d+))?$/)
    if (m) {
      const coeffStr = m[1]
      const coeff = coeffStr === '' || coeffStr === '+' ? 1 : coeffStr === '-' ? -1 : Number(coeffStr)
      const exp = m[2] ? Number(m[2]) : 1
      if (derivMatch) {
        const newCoeff = coeff * exp
        const newExp = exp - 1
        if (newExp === 0) outTerms.push(fmtNum(newCoeff))
        else if (newExp === 1) outTerms.push(`${fmtNum(newCoeff)}x`)
        else outTerms.push(`${fmtNum(newCoeff)}x^${newExp}`)
      } else {
        const newExp = exp + 1
        const newCoeff = coeff / newExp
        outTerms.push(`${fmtNum(newCoeff)}x^${newExp}`)
      }
    } else if (/^[+-]?\d+(?:\.\d+)?$/.test(t)) {
      const c = Number(t)
      if (!derivMatch && c !== 0) {
        outTerms.push(`${fmtNum(c)}x`)
      }
    } else {
      return null
    }
  }

  const joined = outTerms.join(' + ').replace(/\+\s*-/g, '- ') || '0'
  return derivMatch
    ? `도함수 결과: ${joined}`
    : `부정적분 결과: ${joined} + C (적분상수 C 포함)`
}

function solveCombinatorics(line: string): string | null {
  const fact = (n: number): number => {
    let r = 1
    for (let i = 2; i <= n; i++) r *= i
    return r
  }
  const trimmed = line.replace(/\s+/g, '')
  const comb = trimmed.match(/^(\d+)C(\d+)$/)
  if (comb) {
    const n = Number(comb[1])
    const r = Number(comb[2])
    if (r <= n && n <= 20) {
      const val = fact(n) / (fact(r) * fact(n - r))
      return `조합 ${n}C${r} = ${fmtNum(val)} (${n}개 중 순서 없이 ${r}개 선택)`
    }
  }
  const perm = trimmed.match(/^(\d+)P(\d+)$/)
  if (perm) {
    const n = Number(perm[1])
    const r = Number(perm[2])
    if (r <= n && n <= 20) {
      const val = fact(n) / fact(n - r)
      return `순열 ${n}P${r} = ${fmtNum(val)} (${n}개 중 순서대로 ${r}개 나열)`
    }
  }
  const fMatch = trimmed.match(/^(\d+)!$/)
  if (fMatch) {
    const n = Number(fMatch[1])
    if (n <= 20) return `${n}! = ${fmtNum(fact(n))}`
  }
  return null
}

/**
 * 브라우저 내장 범용 수학 추론 엔진 (자체LLM)
 */
export function analyzeMathNoteLocally(content: string): LineHint[] {
  const results: LineHint[] = []
  const lines = content.split('\n')

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i].replace(/\[\[img:[^\]]+\]\]/g, '').trim()
    if (!line) continue

    const calcHint = solvePolynomialCalculus(line)
    if (calcHint) {
      results.push({ lineIndex: i, status: 'ok', hint: calcHint })
      continue
    }

    const combHint = solveCombinatorics(line)
    if (combHint) {
      results.push({ lineIndex: i, status: 'ok', hint: combHint })
      continue
    }

    const ineqHint = solveLinearInequality(line)
    if (ineqHint) {
      results.push({ lineIndex: i, status: 'ok', hint: ineqHint })
      continue
    }

    if (line.includes('=')) {
      const parts = line.split('=')
      if (parts.length === 2) {
        const lhs = parts[0].trim()
        const rhs = parts[1].trim()
        const lhsVal = safeEvalArithmetic(lhs)
        if (rhs === '?' || rhs === '') {
          if (lhsVal !== null) {
            results.push({
              lineIndex: i,
              status: 'question',
              hint: `${lhs}의 계산 결과는 ${lhsVal}입니다. 빈칸을 채워보세요.`,
            })
            continue
          }
        } else {
          const rhsVal = safeEvalArithmetic(rhs)
          if (lhsVal !== null && rhsVal !== null) {
            if (Math.abs(lhsVal - rhsVal) < 1e-9) {
              results.push({ lineIndex: i, status: 'ok', hint: '정확한 등식입니다!' })
            } else {
              results.push({
                lineIndex: i,
                status: 'check',
                hint: `좌변(${lhsVal})과 우변(${rhsVal})이 다릅니다. 계산을 다시 확인해 보세요.`,
              })
            }
            continue
          }
        }

        const quadRes = solveQuadraticEquation(line)
        if (quadRes) {
          results.push({ lineIndex: i, status: 'ok', hint: quadRes.hint, quad: quadRes.quad })
          continue
        }

        const linearHint = solveLinearEquation(line)
        if (linearHint) {
          results.push({ lineIndex: i, status: 'ok', hint: linearHint })
          continue
        }

        if (/[a-zA-Z]/.test(line)) {
          results.push({
            lineIndex: i,
            status: 'question',
            hint: '방정식입니다. 미지수를 한쪽으로 이항하여 정리해 보세요.',
          })
          continue
        }
      }
    }

    const exprVal = safeEvalArithmetic(line)
    if (exprVal !== null && /[+\-*/×÷^]/.test(line)) {
      results.push({
        lineIndex: i,
        status: 'question',
        hint: `이 식의 값은 ${exprVal}입니다. 다음 풀이 단계를 이어서 적어보세요.`,
      })
      continue
    }

    if (/피타고라스|직각삼각형/.test(line)) {
      results.push({
        lineIndex: i,
        status: 'question',
        hint: '직각삼각형에서는 a² + b² = c² (c는 빗변) 관계가 성립합니다.',
      })
    } else if (/이차방정식|근의\s*공식/.test(line)) {
      results.push({
        lineIndex: i,
        status: 'question',
        hint: '판별식 D = b² - 4ac의 부호로 근의 개수를 먼저 확인해 보세요.',
      })
    } else if (/미분|도함수/.test(line)) {
      results.push({
        lineIndex: i,
        status: 'question',
        hint: '각 항의 차수를 앞으로 내리고 차수를 1 줄여 미분해 보세요. (예: 미분 x^3 + 2x)',
      })
    } else if (/적분/.test(line)) {
      results.push({
        lineIndex: i,
        status: 'question',
        hint: '부정적분에서는 적분상수 C를 빠뜨리지 않았는지 확인해 보세요. (예: 적분 3x^2 + 1)',
      })
    } else if (/sin|cos|tan|삼각비|삼각함수/.test(line)) {
      results.push({
        lineIndex: i,
        status: 'question',
        hint: '단위원과 직각삼각형에서 sin²θ + cos²θ = 1, tanθ = sinθ/cosθ 관계를 떠올려 보세요.',
      })
    } else if (/log|로그/.test(line)) {
      results.push({
        lineIndex: i,
        status: 'question',
        hint: '로그의 밑 조건(a>0, a≠1)과 진수 조건(x>0)을 먼저 확인했는지 점검해 보세요.',
      })
    } else if (/등차수열|등비수열|수열/.test(line)) {
      results.push({
        lineIndex: i,
        status: 'question',
        hint: '첫째항(a₁)과 공차(d) 또는 공비(r)를 찾아 일반항 aₙ을 세워보세요.',
      })
    }
  }
  return results
}

const MATHEDU_REPORT_SHEET_URL =
  'https://script.google.com/macros/s/AKfycbxQBW1hKYFSHokaVJMRql-UJpk0t4qMeWMiiy_RFuCLZ5SE4iZytYQkGa9_yoCmm1Ak0Q/exec'

const reportedUnansweredCache = new Set<string>()

/**
 * 로컬 LLM이 답변하지 못한 수학 줄을 기존 오류신고와 동일하게
 * 구글 스프레드시트(Apps Script)에 자동 기록합니다.
 */
export function reportUnansweredToSheet(lines: Array<{ lineIndex: number; text: string }>): void {
  const fresh = lines.filter((item) => {
    const key = item.text.trim()
    if (!key || reportedUnansweredCache.has(key)) return false
    reportedUnansweredCache.add(key)
    return true
  })
  if (fresh.length === 0) return

  const summary = fresh.map((f) => `[L${f.lineIndex + 1}] ${f.text}`).join(' | ')
  try {
    const params = new URLSearchParams({
      action: 'report_issue',
      category: 'mathnote_unanswered_llm',
      page: 'mathnote_app',
      description: summary.slice(0, 500),
      reporter: 'mathnote_auto',
    })
    void fetch(`${MATHEDU_REPORT_SHEET_URL}?${params.toString()}`, {
      method: 'GET',
      mode: 'no-cors',
      cache: 'no-store',
      keepalive: true,
    }).catch(() => {})
  } catch {
    // ignore network errors in offline mode
  }
}

/**
 * 클라이언트(자체LLM/온디바이스LLM)가 답변하지 못한 비어 있지 않은 줄을
 * 구글 스프레드시트(오류신고 방식)에 기록하고, 서버(/api/llm-fallback)로 보내 보강 추론합니다.
 */
export async function fetchServerFallbackHints(
  content: string,
  existingHints: LineHint[],
): Promise<LineHint[]> {
  const answeredSet = new Set(existingHints.map((h) => h.lineIndex))
  const unanswered = content
    .split('\n')
    .map((raw, idx) => ({
      lineIndex: idx,
      text: raw.replace(/\[\[img:[^\]]+\]\]/g, '').trim(),
    }))
    .filter((item) => item.text.length > 0 && !answeredSet.has(item.lineIndex))

  if (unanswered.length === 0) return []

  reportUnansweredToSheet(unanswered)

  try {
    const res = await fetch('/api/llm-fallback', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ lines: unanswered }),
    })
    if (!res.ok) return []
    const data = await res.json()
    return Array.isArray(data?.hints) ? (data.hints as LineHint[]) : []
  } catch {
    return []
  }
}
