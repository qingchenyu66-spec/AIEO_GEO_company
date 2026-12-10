import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { effectScope, nextTick } from 'vue'
import type { SourceAnalysisSummary } from '../../../services/analytics'

const mocks = vi.hoisted(() => ({ fetch: vi.fn(), error: vi.fn() }))
vi.mock('vue', async () => {
  const actual = await vi.importActual<typeof import('vue')>('vue')
  return { ...actual, onMounted: vi.fn(), onUnmounted: vi.fn(), inject: () => ({ brandAsset: actual.ref({
    tenant_id: 124, brand_name: '广东润科', monitored_platforms: ['doubao', 'qianwen', 'deepseek'],
  }) }) }
})
vi.mock('../../../services/analytics', () => ({ getSourceStats: mocks.fetch }))
vi.mock('element-plus', () => ({ ElMessage: { error: mocks.error } }))
vi.mock('../../../composables/usePortalCharts', () => ({ usePortalCharts: () => ({ renderCharts: vi.fn() }) }))
vi.mock('../../../stores/auth', () => ({ useAuthStore: () => ({ session: { identity: { identity_type: 'CUSTOMER' } } }) }))
vi.mock('vue-router', () => ({ useRoute: () => ({ query: {} }) }))
vi.mock('./useCustomerDisplayDate', () => ({ useCustomerDisplayDate: () => ({
  periodLabel: '截至昨日', dateRange: (days: number) => ({ startDate: days === 7 ? '2026-12-03' : '2026-11-10', endDate: '2026-12-09' }),
}) }))
import { useSourceAnalysis } from './useSourceAnalysis'

function deferred() {
  let resolve!: (value: SourceAnalysisSummary) => void
  let reject!: (error: Error) => void
  const promise = new Promise<SourceAnalysisSummary>((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}
const doubao: SourceAnalysisSummary = { tenant_id: 124, source_stats: [
  { title: '抖音视频', url: 'https://www.iesdouyin.com/share/video/1', site: '抖音', platforms: ['doubao'], exposure_terms: ['润科'], count: 3 },
] }
const all: SourceAnalysisSummary = { tenant_id: 124, source_stats: [...doubao.source_stats,
  { title: '其他引用', url: 'https://m.39.net/a', site: '39健康网', platforms: ['qianwen'], exposure_terms: ['润科'], count: 40 },
] }
const scopes: ReturnType<typeof effectScope>[] = []
function setup() {
  const scope = effectScope(); scopes.push(scope)
  return scope.run(() => useSourceAnalysis())!
}
beforeEach(() => { mocks.fetch.mockReset(); mocks.error.mockReset() })
afterEach(() => { scopes.splice(0).forEach(s => s.stop()) })

describe('信源平台切换', () => {
  it('全部平台的旧请求晚返回时不覆盖豆包结果', async () => {
    const old = deferred(), current = deferred()
    mocks.fetch.mockReturnValueOnce(old.promise).mockReturnValueOnce(current.promise)
    const page = setup(); const first = page.loadSummary()
    page.platformFilter.value = 'doubao'; await nextTick()
    current.resolve(doubao); await nextTick(); await nextTick()
    old.resolve(all); await first
    expect(page.websiteShortList.value.map(r => r.domain)).toEqual(['iesdouyin.com'])
    expect(page.sourceTotalCount.value).toBe(3)
    expect(mocks.fetch.mock.calls[1]?.[0].platform).toBe('doubao')
  })
  it('旧请求失败不终止新请求的加载状态，也不弹旧错误', async () => {
    const old = deferred(), current = deferred()
    mocks.fetch.mockReturnValueOnce(old.promise).mockReturnValueOnce(current.promise)
    const page = setup(); const first = page.loadSummary()
    page.platformFilter.value = 'doubao'; await nextTick()
    old.reject(new Error('旧请求失败')); await first
    expect(page.loading.value).toBe(true)
    expect(mocks.error).not.toHaveBeenCalled()
    current.resolve(doubao); await nextTick(); await nextTick()
    expect(page.loading.value).toBe(false)
  })
  it('切换时移除旧排行，接口混入其他平台时仍按豆包过滤', async () => {
    mocks.fetch.mockResolvedValueOnce(all)
    const page = setup(); await page.loadSummary()
    expect(page.sourceTotalCount.value).toBe(43)
    const current = deferred(); mocks.fetch.mockReturnValueOnce(current.promise)
    page.platformFilter.value = 'doubao'; await nextTick()
    expect(page.websiteShortList.value).toEqual([])
    current.resolve(all); await nextTick(); await nextTick()
    expect(page.websiteShortList.value.map(r => r.displayName)).toEqual(['抖音'])
    expect(page.sourceTotalCount.value).toBe(3)
  })
  it('切换日期后旧结果不能回填', async () => {
    const old = deferred(), current = deferred()
    mocks.fetch.mockReturnValueOnce(old.promise).mockReturnValueOnce(current.promise)
    const page = setup(); const first = page.loadSummary()
    page.datePreset.value = '30'; await nextTick()
    current.resolve(doubao); await nextTick(); await nextTick()
    old.resolve(all); await first
    expect(page.sourceTotalCount.value).toBe(3)
  })
})
