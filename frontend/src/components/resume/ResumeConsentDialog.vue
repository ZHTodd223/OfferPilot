<script setup lang="ts">
import { ref, watch } from 'vue'
import { CircleAlert, LoaderCircle, ShieldCheck, Sparkles } from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogTitle } from '@/components/ui/dialog'

const props = defineProps<{
  open: boolean
  busy: boolean
  error: string
  isMock: boolean
  filename: string
}>()
const emit = defineEmits<{ 'update:open': [open: boolean]; confirm: [] }>()

const agreed = ref(false)
const elapsedSeconds = ref(0)
watch(
  () => props.busy,
  (busy, _, onCleanup) => {
    if (!busy) return
    elapsedSeconds.value = 0
    const started = performance.now()
    const timer = window.setInterval(() => {
      elapsedSeconds.value = Math.floor((performance.now() - started) / 1000)
    }, 500)
    onCleanup(() => window.clearInterval(timer))
  },
)
watch(
  () => props.open,
  (open) => {
    if (open) agreed.value = false
  },
)
function setOpen(open: boolean): void {
  if (!props.busy) emit('update:open', open)
}
</script>

<template>
  <Dialog :open="open" @update:open="setOpen">
    <DialogContent :show-close-button="!busy" class="max-w-[540px] p-0">
      <div class="dialog-head">
        <span class="dialog-icon"><Sparkles :size="19" /></span>
        <div>
          <DialogTitle class="dialog-title">{{ busy ? '正在提取简历' : '授权 AI 信息提取' }}</DialogTitle>
          <DialogDescription class="dialog-desc">{{ busy ? '提取完成后会打开草稿供你核对。' : isMock ? '生成待核对的演示草稿。' : '将简历文本发送给已配置的模型，生成待核对的草稿。' }}</DialogDescription>
        </div>
      </div>
      <div class="dialog-body">
        <div class="target-file">
          <span>待处理文件</span>
          <strong>{{ filename || '当前简历草稿' }}</strong>
        </div>
        <div v-if="busy" class="extract-progress">
          <div class="progress-status">
            <span id="resume-extract-progress" role="status">正在生成结构化草稿…</span>
            <span>已等待 {{ elapsedSeconds }} 秒</span>
          </div>
          <progress aria-labelledby="resume-extract-progress" />
        </div>
        <label v-if="!busy" class="consent-check">
          <input v-model="agreed" type="checkbox" />
          <span>{{ isMock ? '同意开始模拟提取。' : '同意将简历文本发送给当前模型，用于本次信息提取。' }}</span>
        </label>
        <div v-if="error && !busy" class="form-error" role="alert"><CircleAlert :size="14" /><span>{{ error }}</span></div>
      </div>
      <div class="dialog-foot">
        <Button v-if="!busy" variant="outline" @click="setOpen(false)">暂不授权</Button>
        <Button :disabled="busy || !agreed" @click="emit('confirm')">
          <LoaderCircle v-if="busy" :size="14" class="spin" />
          <ShieldCheck v-else :size="14" />
          {{ busy ? '正在提取…' : isMock ? '同意并模拟提取' : '同意并开始提取' }}
        </Button>
      </div>
    </DialogContent>
  </Dialog>
</template>

<style scoped>
.dialog-head { display: flex; align-items: flex-start; gap: 12px; padding: 20px 22px 12px; }
.dialog-icon { display: flex; width: 38px; height: 38px; flex: 0 0 auto; align-items: center; justify-content: center; border-radius: 11px; background: #eef0ff; color: #6366f1; }
.dialog-title { margin: 0; color: #242438; font-size: 17px; font-weight: 600; letter-spacing: -0.015em; }
.dialog-desc { margin: 4px 0 0; color: #73778e; font-size: 11.5px; line-height: 1.6; }
.dialog-body { display: grid; gap: 12px; padding: 4px 22px 16px; }
.target-file { display: flex; flex-wrap: wrap; align-items: center; gap: 7px; padding: 8px 10px; border: 1px solid #e7e9f2; border-radius: 8px; background: #fafbfe; font-size: 11px; color: #888ca3; }
.target-file strong { color: #454862; font-weight: 600; overflow-wrap: anywhere; }
.consent-explain p { margin: 0; }
.extract-progress { display: grid; gap: 8px; color: #4b5070; font-size: 12px; }
.progress-status { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 8px; }
.extract-progress progress { width: 100%; height: 9px; accent-color: #6366f1; }
.consent-check { display: flex; align-items: flex-start; gap: 8px; cursor: pointer; color: #3e415d; font-size: 12px; line-height: 1.65; }
.consent-check input { width: 15px; height: 15px; flex: 0 0 auto; margin-top: 2px; accent-color: #6366f1; }
.form-error { display: flex; align-items: flex-start; gap: 6px; padding: 9px 10px; border: 1px solid #f0cdcb; border-radius: 8px; background: #fff5f4; color: #a74646; font-size: 11.5px; line-height: 1.55; }
.dialog-foot { display: flex; justify-content: flex-end; gap: 8px; padding: 12px 22px 18px; border-top: 1px solid #eef0f6; }
.spin { animation: consent-spin 850ms linear infinite; }
@keyframes consent-spin { to { transform: rotate(360deg); } }
@media (max-width: 520px) {
  .dialog-head { padding: 18px 18px 10px; }
  .dialog-body { padding: 4px 18px 14px; }
  .dialog-foot { padding: 12px 18px 16px; flex-wrap: wrap; }
}
</style>
