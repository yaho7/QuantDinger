<template>
  <div class="broker-panel schwab">
    <div class="bp-status-card row">
      <div class="bp-status-left">
        <div class="bp-status-icon"><a-icon type="bank" /></div>
        <div class="bp-status-meta">
          <strong class="bp-status-name">Charles Schwab</strong>
          <div><a-badge :status="bound ? 'success' : 'default'" /> {{ $t(status) }}</div>
          <small>{{ $t('summary') }}</small>
        </div>
      </div>
      <a-button icon="reload" :loading="busy" :disabled="!!pending" @click="refresh">{{ $t('reload') }}</a-button>
    </div>
    <a-alert v-if="notice" :type="notice === 'success' ? 'success' : 'error'" show-icon :message="$t(notice)" />
    <template v-if="oauth">
      <a-steps size="small" :current="bound ? 2 : (pending || oauth.configured ? 1 : 0)">
        <a-step v-for="step in ['setup','sign','check']" :key="step" :title="$t(step)" />
      </a-steps>
      <div v-if="oauth.refresh_expires_at" class="row">
        <span>{{ $t('deadline') }} · {{ new Date(oauth.refresh_expires_at * 1000).toLocaleString() }}</span>
        <a-tag v-if="bound" :color="minutes <= 1440 ? 'orange' : 'green'">{{ $t('remaining', { n: minutes }) }}</a-tag>
      </div>
      <a-form v-if="editing && !pending" layout="vertical" class="broker-form">
        <a href="https://developer.schwab.com/" target="_blank" rel="noopener noreferrer">{{ $t('portal') }} ↗</a>
        <p>{{ $t('instructions') }}</p>
        <a-form-item :label="$t('callback')">
          <a-input v-model.trim="callback" :disabled="busy" />
          <a-button v-if="secure" type="link" @click="callback = suggested">{{ $t('auto') }}</a-button>
          <a-button v-if="secure" type="link" icon="copy" @click="copy">{{ $t('copy') }}</a-button>
        </a-form-item>
        <template v-if="!oauth.has_refresh_token">
          <a-form-item label="App Key"><a-input v-model.trim="key" :disabled="busy" autocomplete="off" /></a-form-item>
          <a-form-item label="App Secret"><a-input-password v-model.trim="secret" :disabled="busy" autocomplete="new-password" /></a-form-item>
        </template>
      </a-form>
      <div v-if="!pending" class="row">
        <a-button type="primary" icon="link" :loading="busy" :disabled="!oauth.configured && !(key && secret)" @click="begin">{{ $t(oauth.has_refresh_token ? 'renew' : 'start') }}</a-button>
        <a-button v-if="oauth.configured" :disabled="busy" @click="editing = !editing; callback = oauth.callback_url">{{ $t(editing ? 'cancel' : 'edit') }}</a-button>
      </div>
      <div v-else class="guide">
        <a-alert type="info" :message="$t('waiting')" :description="$t(automatic ? 'automatic' : 'manual')" show-icon />
        <a :href="pending.authorize_url" target="_blank" rel="noopener noreferrer">{{ $t('popup') }} ↗</a>
        <a-input-password v-model.trim="pasted" autocomplete="off" :placeholder="$t('paste')" @pressEnter="manual" />
        <div class="row">
          <a-button type="primary" :disabled="!pasted" @click="manual">{{ $t('submit') }}</a-button>
          <a-button @click="cancel">{{ $t('cancel') }}</a-button>
        </div>
      </div>
      <div class="guide">
        <div v-for="kind in ['market','trader']" :key="kind" class="row">
          <strong>{{ kind === 'market' ? 'Market Data' : 'Trader API' }}</strong>
          <a-badge :status="!checks[kind] ? 'default' : checks[kind] === 'ok' ? 'success' : 'warning'" />
          <span>{{ $t(kind === 'trader' && checks.accounts ? 'count' : checks[kind] || 'unused', { n: checks.accounts }) }}</span>
        </div>
        <small>{{ $t(active ? 'active' : 'inactive') }}</small>
      </div>
    </template>
    <div class="guide">
      <div class="row"><strong>{{ $t('reminder') }}</strong><a-switch v-model="enabled" :disabled="!loaded" /></div>
      <small>{{ $t('hours') }}</small>
      <div class="row">
        <a-input v-model="hours" :disabled="!enabled || !loaded" style="max-width:210px" />
        <a-button v-if="loaded" :loading="saving" @click="save">{{ $t('save') }}</a-button>
        <a-button v-else @click="loadSettings">{{ $t('retry') }}</a-button>
      </div>
      <span role="status">{{ reminderInfo && $t(reminderInfo) }}</span>
    </div>
  </div>
</template>
<script>
import { api, callbackPath, connected, parseReturn } from './schwab'
import messages from './schwabMessages'
export default {
  i18n: { messages, fallbackLocale: 'en-US' },
  data () {
    return {
      oauth: null,
active: false,
checks: {},
notice: '',
busy: false,
editing: false,
key: '',
secret: '',
      callback: '',
pasted: '',
pending: null,
now: Date.now(),
enabled: true,
hours: '',
loaded: false,
      saving: false,
reminderInfo: '',
secure: location.protocol === 'https:',
suggested: location.origin + callbackPath
    }
  },
  computed: {
    minutes () { return Math.ceil((this.oauth.refresh_expires_at * 1000 - this.now) / 60000) },
    bound () { return connected(this.oauth) && (!this.oauth.refresh_expires_at || this.minutes > 0) },
    status () { return !this.oauth ? (this.notice || 'loading') : this.bound ? 'connected' : this.oauth.has_refresh_token ? 'expired' : 'offline' },
    automatic () { return this.secure && this.pending.callback_url === this.suggested && 'BroadcastChannel' in window }
  },
  watch: { bound (v) { this.$emit('connected', v) } },
  mounted () {
    this.refresh()
    this.loadSettings()
    this.clock = setInterval(() => { this.now = Date.now() }, 30000)
  },
  deactivated () { this.cancel() },
  beforeDestroy () { this.gone = true; this.cancel(); clearInterval(this.clock) },
  methods: {
    async copy () {
      try { await navigator.clipboard.writeText(this.callback); this.$message.success(this.$t('copied')) } catch (_) { this.$message.error(this.$t('failed')) }
    },
    async loadSettings () {
      try {
        const r = await api(this, 'reminders')
        this.hours = r.hours.join(', ')
        this.enabled = r.enabled
        this.loaded = true
        this.reminderInfo = ''
      } catch (_) { this.reminderInfo = 'errorSave' }
    },
    async save () {
      const hours = this.hours.split(/[,，]/).map(Number)
      if (hours.length > 12 || hours.some(h => !Number.isInteger(h) || h < 1 || h > 167)) {
        this.reminderInfo = 'incorrect'
        return
      }
      this.saving = true
      try {
        const saved = await api(this, 'reminders', { enabled: this.enabled, hours })
        this.hours = saved.hours.join(', ')
        this.reminderInfo = 'saved'
      } catch (_) { this.reminderInfo = 'errorSave' } finally { this.saving = false }
    },
    async load () {
      const data = await api(this, 'status')
      this.oauth = data.oauth
      this.active = data.route_active_for_us_stock
      this.editing = !this.oauth.configured
      this.callback = this.editing && this.secure && this.oauth.callback_url === 'https://127.0.0.1' ? this.suggested : this.oauth.callback_url
      this.$emit('connected', this.bound)
    },
    async refresh () {
      if (this.busy || this.pending) return
      this.busy = true
      this.notice = ''
      this.checks = {}
      try {
        await this.load()
        if (this.bound) this.checks = await api(this, 'verify', {})
      } catch (_) { this.notice = 'failed' } finally { this.busy = false }
    },
    cancel () {
      clearTimeout(this.timer)
      if (this.channel) this.channel.close()
      this.pending = null
      this.pasted = ''
    },
    async begin () {
      this.busy = true
      this.notice = ''
      const popup = window.open('about:blank', '_blank')
      if (popup) popup.opener = null
      try {
        const url = new URL(this.callback)
        if (url.protocol !== 'https:' || url.username || url.password || url.search || url.hash) throw new Error()
        if (!this.oauth.configured || this.key || this.secret || this.callback !== this.oauth.callback_url) {
          const settings = { SCHWAB_CALLBACK_URL: this.callback }
          if ((this.key || this.secret) && !(this.key && this.secret)) throw new Error()
          if (this.key && this.secret) Object.assign(settings, { SCHWAB_APP_KEY: this.key, SCHWAB_APP_SECRET: this.secret })
          await api(this, 'save', { data_source: settings })
          this.key = this.secret = ''
          await this.load()
        }
        const pending = await api(this, 'authorize-url')
        const target = new URL(pending.authorize_url)
        if (!this.oauth.configured || this.gone || target.origin !== 'https://api.schwabapi.com' || !pending.state ||
          new URL(pending.callback_url).href !== url.href) throw new Error()
        this.pending = pending
        this.editing = false
        if (this.automatic) {
          this.channel = new BroadcastChannel('qd-schwab-' + pending.state)
          this.channel.onmessage = e => {
            if (this.pending !== pending || e.data.state !== pending.state) return
            this.channel.postMessage('received')
            this.finish(e.data)
          }
        }
        this.timer = setTimeout(() => { this.cancel(); this.notice = 'timeout' }, 600000)
        if (popup && !popup.closed) popup.location.replace(pending.authorize_url)
      } catch (_) {
        if (popup) popup.close()
        this.cancel()
        this.notice = 'failed'
      } finally { this.busy = false }
    },
    manual () {
      try { this.finish(parseReturn(this.pasted, this.pending)) } catch (_) { this.notice = 'invalid' }
    },
    async finish (result) {
      if (!this.pending || this.pending.state !== result.state || this.busy) return
      this.cancel()
      if (result.denied || !result.code) { this.notice = result.denied ? 'denied' : 'invalid'; return }
      this.busy = true
      this.checks = {}
      try {
        const state = await api(this, 'exchange-code', { code: result.code })
        if (!connected(state)) throw new Error()
        this.oauth = state
        this.notice = 'success'
        try { this.checks = await api(this, 'verify', {}) } catch (_) { this.checks = { market: 'failed', trader: 'failed' } }
      } catch (_) { this.notice = 'failed' } finally { this.busy = false }
    }
  }
}
</script>
<style scoped>
.schwab,.guide{display:flex;flex-direction:column;gap:16px;color:var(--ba-text);min-width:0}
.guide,.broker-form,.bp-status-card{background:var(--ba-surface);border:1px solid var(--ba-border);border-radius:8px;padding:16px}
.row,.bp-status-left{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.bp-status-card{justify-content:space-between}
.bp-status-icon{font-size:28px;color:#1685c4}
small,p{font-size:13px;color:var(--ba-text-secondary);overflow-wrap:anywhere}
.broker-form p{margin:8px 0}
</style>
