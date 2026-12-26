<script setup>
import metrics from './data/metrics.json'

const { asOf, collection, uptime, snapshots, records, upstream } = metrics
const number = new Intl.NumberFormat('zh-TW')
const count = (value) => number.format(value)
const cards = [
  {
    label: '原始擷取批次',
    value: count(collection.batches),
    detail: `全部成功，失敗 ${count(collection.failures)}`,
  },
  {
    label: '驗收後運作天數',
    value: `${count(uptime.days)} 天`,
    detail: uptime.missingMinutes === 0 ? '每分鐘擷取零缺漏' : `缺漏 ${count(uptime.missingMinutes)} 分鐘`,
  },
  {
    label: `${snapshots.intervalMinutes} 分鐘快照時間槽`,
    value: count(snapshots.slots),
    detail: `${snapshots.missingSlots === 0 ? '零缺漏' : `缺漏 ${count(snapshots.missingSlots)} 槽`}，最新每槽 ${count(snapshots.stationsPerSlot)} 站`,
  },
  {
    label: '站點快照筆數',
    value: `${count(records.countInTenThousands)} 萬筆`,
    detail: `有效資料 ${count(records.validPercent)}%`,
  },
]

const lineAddFriendUrl = 'https://line.me/R/ti/p/@804ybjry'
const repoUrl = 'https://github.com/spurs0929/youbike-data-mvp'

const pipeline = [
  { title: 'YouBike 開放資料', detail: '臺北市即時 JSON' },
  { title: '每分鐘擷取', detail: 'cron＋flock，原始 gzip' },
  { title: `驗證與 ${snapshots.intervalMinutes} 分鐘快照`, detail: 'Pandas' },
  { title: 'PostgreSQL 16', detail: '站點快照與事件紀錄', storage: true },
  { title: 'FastAPI', detail: 'Caddy HTTPS' },
  { title: 'LINE Bot', detail: 'Redis 限流、OpenAI 輔助查詢' },
]
</script>

<template>
  <header class="site-header">
    <div class="container header-inner">
      <div class="brand">
        <span class="brand-icon" aria-hidden="true">🚲︎</span>
        <span>YouBike 2.0 資料管線與查詢系統（非官方）</span>
      </div>
      <nav aria-label="專案連結">
        <a class="button" :href="repoUrl">GitHub 原始碼</a>
        <a class="button primary" href="#line-bot">加入 LINE Bot</a>
      </nav>
    </div>
  </header>

  <main class="container">
    <div class="intro">
      <h1>每分鐘擷取、每 {{ snapshots.intervalMinutes }} 分鐘快照的 YouBike 資料管線</h1>
      <p>定時擷取臺北市 YouBike 2.0 即時資料，驗證後寫入 PostgreSQL 站點快照，並透過 FastAPI 與 LINE Bot 提供站點查詢。</p>
    </div>

    <section aria-labelledby="metrics-heading">
      <div class="section-heading">
        <h2 id="metrics-heading">資料擷取成果</h2>
        <p>資料截至 <time :datetime="asOf">{{ asOf.slice(0, 16).replace('T', ' ') }}</time>（台灣時間）</p>
      </div>
      <dl class="metric-grid">
        <div v-for="card in cards" :key="card.label" class="panel metric">
          <dt>{{ card.label }}</dt>
          <dd class="metric-value">{{ card.value }}</dd>
          <dd class="metric-detail">{{ card.detail }}</dd>
        </div>
      </dl>
      <p class="note">資料驗證偵測到 {{ count(upstream.interruptions) }} 次大規模資料過期事件（上游資料時間未更新），共 {{ count(upstream.excludedSlots) }} 個時間槽、約 {{ count(upstream.excludedRecordsInTenThousands) }} 萬筆，已排除在有效資料外。</p>
    </section>

    <section aria-labelledby="architecture-heading">
      <h2 id="architecture-heading">系統架構</h2>
      <ol class="panel pipeline" role="list">
        <li v-for="step in pipeline" :key="step.title" :class="{ storage: step.storage }">
          <strong>{{ step.title }}</strong>
          <span>{{ step.detail }}</span>
        </li>
      </ol>
    </section>

    <section id="line-bot" class="panel line-panel" aria-labelledby="line-heading">
      <div>
        <h2 id="line-heading">用 LINE 查站點</h2>
        <p>傳送站名或位置即可查詢；輸入『說明』看用法，輸入『隱私』看隱私說明</p>
        <a class="button primary" :href="lineAddFriendUrl" target="_blank" rel="noopener noreferrer">加入好友（@804ybjry）</a>
      </div>
      <img class="qr-code" src="/line-qr.svg" width="132" height="132" alt="LINE 加好友 QR Code（@804ybjry）">
    </section>
  </main>

  <footer class="site-footer">
    <div class="container">
      <p>本網站為個人開發之非官方公共自行車資料查詢工具，僅供學習及技術展示使用，與 YouBike 微笑單車股份有限公司及臺北市政府無隸屬、合作或授權關係。</p>
      <p>資料來源：臺北市政府資料開放平台。即時資訊可能因資料更新延遲而與實際站點狀況有所差異。</p>
      <p><a :href="repoUrl">GitHub 原始碼</a></p>
    </div>
  </footer>
</template>
