<script setup>
import { computed } from 'vue'
import { withBase } from 'vitepress'

const props = defineProps({ locale: { type: String, default: 'en' } })

const quickDeploy = `git clone https://github.com/cyber-tao/VidHarbor.git
cd VidHarbor
./deploy.sh`

const copy = {
  en: {
    headline: 'Self-hosted multi-platform video library',
    lead: 'Download videos from YouTube, Bilibili, TikTok, and Douyin. Collect them in batches or on a schedule, then find and play them in a searchable local MP4 library.',
    start: 'Get started',
    source: 'GitHub source',
    pillars: [
      { title: 'Collect', text: 'Paste share links, download from trending charts in batches, and schedule recurring downloads.' },
      { title: 'Organize', text: 'Remux or hardware-transcode to H.265/H.264 MP4. Find videos by title or tag and switch subtitle tracks in the player.' },
      { title: 'Translate and dub', text: 'Queue multiple languages, review translations, and fine-tune individual speakers’ voices.' },
    ],
    windows: 'Windows PowerShell: replace the last line with',
    docker: 'Requires Docker with Compose v2. After deployment, open',
  },
  zh: {
    headline: '自托管多平台视频库',
    lead: '从 YouTube、哔哩哔哩、TikTok 和抖音批量下载或定时追更，统一整理为 MP4，在本地视频库检索和播放。',
    start: '快速开始',
    source: 'GitHub 源码',
    pillars: [
      { title: '采集下载', text: '粘贴分享口令，从热门榜单批量下载，也可设置定时任务持续追更。' },
      { title: '整理入库', text: '无损封装或硬件加速转码为 H.265/H.264 MP4，按标题或标签检索，并在播放器中切换字幕轨。' },
      { title: '翻译配音', text: '一次提交多个目标语种，在工作台查看译文、审校替换措辞，并按说话人调整音色。' },
    ],
    windows: 'Windows PowerShell：将最后一行换成',
    docker: '需安装 Docker 与 Compose v2。部署完成后访问',
  },
}

const content = computed(() => copy[props.locale] ?? copy.en)
const quickstart = computed(() => withBase(`${props.locale === 'zh' ? '/zh' : ''}/guide/quickstart.html`))
</script>

<template>
  <header class="vh-hero-section">
    <div class="vh-hero-topline"><span class="vh-brand-name">VidHarbor · 影坞</span></div>
    <h1 class="vh-hero-headline">{{ content.headline }}</h1>
    <p class="vh-hero-lead">{{ content.lead }}</p>

    <div class="vh-cta-row">
      <a class="vh-btn vh-btn-primary" :href="quickstart">{{ content.start }} →</a>
      <a class="vh-btn vh-btn-secondary" href="https://github.com/cyber-tao/VidHarbor">{{ content.source }} ↗</a>
    </div>

    <div class="vh-feature-strip">
      <article v-for="(pillar, index) in content.pillars" :key="pillar.title" class="vh-feature-pillar">
        <h2 class="vh-pillar-head">
          <span class="vh-pillar-icon" aria-hidden="true">0{{ index + 1 }}</span>
          <span class="vh-pillar-title">{{ pillar.title }}</span>
        </h2>
        <p class="vh-pillar-desc">{{ pillar.text }}</p>
      </article>
    </div>

    <div class="vh-quick-cmd">
      <pre class="vh-quick-cmd-code"><code>{{ quickDeploy }}</code></pre>
      <div class="vh-quick-cmd-note">
        <p>{{ content.windows }} <code>.\deploy.ps1</code>{{ locale === 'zh' ? '。' : '.' }}</p>
        <p>{{ content.docker }} <code>http://127.0.0.1:8666</code>{{ locale === 'zh' ? '。' : '.' }}</p>
      </div>
    </div>
  </header>
</template>
