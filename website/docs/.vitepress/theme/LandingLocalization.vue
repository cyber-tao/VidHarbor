<script setup>
import { computed } from 'vue'
import { withBase } from 'vitepress'

const props = defineProps({ locale: { type: String, default: 'en' } })

const copy = {
  en: {
    eyebrow: 'One workbench, multiple languages',
    title: 'Subtitle translation and dubbing',
    summary: 'Choose a library video and one or more target languages. Follow each step in the workbench, compare original and dubbed playback, and download SRT, VTT, or a dubbed MP4 depending on the task.',
    modes: [
      { title: 'Translate subtitles', text: 'Use existing captions or transcribe the original dialogue, then translate the text into the selected languages.' },
      { title: 'Dub from subtitles', text: 'Generate speech from translated lines and mix it with the separated music and ambience locally.' },
      { title: 'Translate original speech', text: 'Choose Volcengine source-guided dubbing with speaker matching, or use OpenAI direct speech translation.' },
    ],
    shots: [
      {
        key: 'voices', height: 405, title: 'Change one speaker’s voice',
        alt: 'Matching voices stage with two speakers and a draft voice change for the host',
        text: 'In a supported Volcengine dub, change a voice for one speaker and generate a separate result. The previous version stays available.',
      },
      {
        key: 'compliance', height: 540, title: 'Language compliance review',
        alt: 'Translation stage showing original lines, suggested replacements, and the reasons for each change',
        text: 'Optionally review text for an audience or region. Compare replacements and edit the wording before creating a new result. Model suggestions are not a guarantee of legal compliance.',
      },
    ],
    sample: 'Screenshots of the workbench with sample data. Select an image to view it at full size.',
    guide: 'Try the translation and dubbing workflow',
  },
  zh: {
    eyebrow: '一个工作台，多种目标语言',
    title: '翻译配音',
    summary: '从视频库选择素材和目标语种，在工作台查看各阶段进度，对比原声和配音。根据任务类型，可下载 SRT、VTT 或配音 MP4。',
    modes: [
      { title: '翻译字幕', text: '优先使用已有字幕，需要时转写原声对白，再翻译到选定的语言。' },
      { title: '按字幕配音', text: '按译文合成对白，将分离出的音乐和环境音在本机混入配音。' },
      { title: '原声传译', text: '可选择火山原声参考配音，按说话人匹配音色；也可选择 OpenAI 原声直译。' },
    ],
    shots: [
      {
        key: 'voices', height: 405, title: '按说话人更换音色',
        alt: '匹配音色阶段显示两位说话人及主持人的换声草稿',
        text: '对支持修订的火山原声参考配音，可只替换指定说话人的音色，生成独立结果，保留原配音。',
      },
      {
        key: 'compliance', height: 524, title: '语言合规审校',
        alt: '翻译字幕阶段对照原文、替换前后的译文及修改原因',
        text: '可选按受众或地区审校译文，查看替换记录并编辑措辞，再生成新结果。模型建议不保证法律合规。',
      },
    ],
    sample: '配图为使用示例数据拍摄的工作台界面，点击可查看原图。',
    guide: '查看翻译配音操作指南',
  },
}

const content = computed(() => copy[props.locale] ?? copy.en)
const quickstart = computed(() => withBase(`${props.locale === 'zh' ? '/zh' : ''}/guide/quickstart.html`))
const screenshots = computed(() => content.value.shots.map((shot) => ({
  ...shot,
  src: withBase(`/screenshots/localization-${shot.key}-${props.locale === 'zh' ? 'zh' : 'en'}-dark.png`),
})))
</script>

<template>
  <section class="vh-section vh-localization-section" id="localization" aria-labelledby="localization-title">
    <div class="vh-section-header">
      <div class="vh-eyebrow">{{ content.eyebrow }}</div>
      <h2 class="vh-section-title" id="localization-title">{{ content.title }}</h2>
      <p class="vh-section-desc">{{ content.summary }}</p>
    </div>

    <div class="vh-grid-3">
      <article v-for="mode in content.modes" :key="mode.title" class="vh-card">
        <h3>{{ mode.title }}</h3>
        <p>{{ mode.text }}</p>
      </article>
    </div>

    <div class="vh-grid-2 vh-workbench-gallery">
      <figure v-for="shot in screenshots" :key="shot.key" class="vh-figure">
        <a :href="shot.src"><img :src="shot.src" :alt="shot.alt" width="780" :height="shot.height" loading="lazy" /></a>
        <figcaption class="vh-figcaption">
          <strong>{{ shot.title }}</strong> {{ shot.text }}
        </figcaption>
      </figure>
    </div>
    <p class="vh-screenshot-note">{{ content.sample }}</p>
    <a class="vh-btn vh-btn-secondary" :href="`${quickstart}#localization`">{{ content.guide }} →</a>
  </section>
</template>
