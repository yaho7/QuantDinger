<template>
  <span v-if="allowed">
    <a-button icon="folder-open" @click="open">{{ $t('title') }}</a-button>
    <a-drawer
      :wrap-class-name="dark ? 'qd-project-dark' : ''"
      :visible="visible"
      :title="$t('title')"
      width="min(820px, 100vw)"
      :keyboard="!terminal"
      @close="close">
      <div class="projects">
        <div class="binding">
          <div class="line">
            <a-icon type="github" /><strong>GitHub</strong>
            <a-tag v-if="connected" color="green">{{ login }} · {{ $t('minutes', { n: Math.ceil(left / 60) }) }}</a-tag>
            <a-button v-if="configured && !connected && !device" type="primary" :disabled="busy" @click="run('authorize')">{{ $t('connect') }}</a-button>
            <a-button v-if="device || connected" :disabled="busy" @click="run('disconnect')">{{ $t(device ? 'cancel' : 'disconnect') }}</a-button>
          </div>
          <template v-if="!configured">
            <a href="https://github.com/settings/apps" target="_blank" rel="noopener noreferrer">{{ $t('app') }} ↗</a>
            <small>{{ $t('setup') }}</small>
          </template>
          <template v-else-if="device">
            <div class="line">
              <code>{{ device }}</code>
              <a-button type="primary" icon="copy" @click="verifyDevice">{{ $t('verify') }}</a-button>
            </div>
            <small role="status">{{ $t('waiting', { n: left }) }}</small>
          </template>
          <small v-else>{{ $t(connected ? 'private' : 'guide') }}</small>
        </div>
        <p>{{ $t('intro') }}</p>
        <div class="line">
          <a-select :value="name || undefined" :disabled="busy" :placeholder="$t('project')" @change="select">
            <a-select-option v-for="item in projects" :key="item" :value="item">{{ item }}</a-select-option>
          </a-select>
          <a-button :disabled="busy" icon="plus" @click="select('')">{{ $t('create') }}</a-button>
          <div class="line">
            <a-input v-model.trim="repository" :placeholder="$t('repo')" />
            <a-button type="primary" :disabled="busy || !repository || !(name || draft)" @click="run(name ? 'pull' : 'clone')">
              {{ $t(name ? 'pull' : 'clone') }}
            </a-button>
          </div>
          <template v-if="name">
            <div class="line">
              <a-tag color="blue"><a-icon type="branches" /> {{ status.branch }}</a-tag>
              <code>{{ (status.head || '').slice(0, 12) || $t('empty') }}</code>
              <a-button icon="reload" :disabled="busy" @click="run('status')">{{ $t('refresh') }}</a-button>
              <a-button :disabled="busy" @click="run('diff')">{{ $t('diff') }}</a-button>
            </div>
            <pre class="changes">{{ status.changes || $t('clean') }}</pre>
            <div class="line">
              <a-auto-complete v-model="branch" :data-source="status.branches || []" :placeholder="$t('branch')" />
              <a-button :disabled="busy || !branch" @click="run('branch')">{{ $t('newBranch') }}</a-button>
              <a-button :disabled="busy || !branch" @click="run('switch')">{{ $t('switch') }}</a-button>
            </div>
            <div class="line">
              <a-input v-model.trim="message" :placeholder="$t('message')" :max-length="256" />
              <a-popconfirm :title="$t('commitAll')" @confirm="run('commit')">
                <a-button :disabled="busy || !message">{{ $t('commit') }}</a-button>
              </a-popconfirm>
            </div>
            <strong>{{ $t('files') }}</strong>
            <div class="line">
              <a-input v-model.trim="path" :disabled="busy" @change="clearPreview" />
              <a-button :disabled="busy" @click="run('read')">{{ $t('read') }}</a-button>
              <a-button :disabled="busy || !status.head" @click="run('revision')">{{ $t('head') }}</a-button>
              <a-popconfirm :title="$t('replace')" @confirm="run('write')">
                <a-button :disabled="busy || !code">{{ $t('write') }}</a-button>
              </a-popconfirm>
            </div>
            <div v-if="preview" class="line">
              <code>{{ preview.revision || path }}</code>
              <a-popconfirm :title="$t('overwrite')" @confirm="apply">
                <a-button type="primary" :disabled="busy">{{ $t('import') }}</a-button>
              </a-popconfirm>
              <a-button :disabled="busy" @click="pythonVisible = !pythonVisible">Open Python</a-button>
            </div>
            <pre v-if="output || preview">{{ preview ? preview.code : output }}</pre>
            <template v-if="preview && pythonVisible">
              <a-alert type="warning" show-icon :message="$t('pythonWarning')" />
              <div v-if="!sourceId" class="line">
                <a-input v-model.trim="sourceName" :disabled="busy" :placeholder="$t('sourceName')" :max-length="80" />
                <a-button type="primary" :disabled="busy || !sourceName" @click="savePreview">{{ $t('savePython') }}</a-button>
              </div>
              <a-alert v-else type="success" show-icon :message="$t('savedPython', { id: sourceId, name: sourceName })" />
              <div v-if="sourceId && !signalId" class="line">
                <label>{{ $t('capital') }} <a-input-number v-model="capital" :disabled="busy" :min="0.01" /></label>
                <a-button :disabled="busy || !capital" @click="savePreview">{{ $t('createSignal') }}</a-button>
              </div>
              <a-alert v-if="signalId" type="success" show-icon :message="$t('savedSignal', { id: signalId })" />
            </template>
            <div class="line">
              <a-button icon="code" @click="terminal ? stop() : start()">{{ $t(terminal ? 'close' : 'terminal') }}</a-button>
              <a-popconfirm :title="$t('review')" @confirm="run('sync')">
                <a-button :disabled="busy">{{ $t('sync') }} · uv</a-button>
              </a-popconfirm>
            </div>
            <div v-show="terminal" key="workspace-terminal" ref="shell" class="console" />
          </template>
          <a-spin v-if="busy" />
          <a-alert v-if="error" type="error" show-icon :message="error" />
        </div>
      </div></a-drawer>
  </span>
</template>

<script>
import { compileScriptSource, createScriptSource, createStrategy } from '@/api/strategy'
import { savePython, createSignal } from './openPython'
import messages from './messages'
import { Terminal } from '@xterm/xterm'
import { FitAddon } from '@xterm/addon-fit'
import '@xterm/xterm/css/xterm.css'

const api = '/api/workspaces/v1/'
export default {
  i18n: { messages, fallbackLocale: 'en-US' },
  props: { dark: Boolean, code: { type: String, default: '' } },
  data () {
    return {
      visible: false,
busy: false,
allowed: false,
configured: false,
connected: false,
      login: '',
left: 0,
terminal: false,
      name: '',
draft: '',
repository: '',
message: '',
branch: '',
projects: [],
status: {},
device: '',
      path: 'strategy.py',
output: '',
error: '',
preview: null,
      pythonVisible: false,
      sourceId: null,
      signalId: null,
      sourceName: '',
      capital: 10000,
version: ''
    }
  },
  mounted () { this.run('list') },
  beforeDestroy () { this.close() },
  deactivated () { this.close() },
  methods: {
    open () {
      if (this.busy) return
      this.clearPreview()
      this.visible = true
      this.run('list').then(() => { if (this.name && this.visible) this.run('status') })
    },
    close () {
      this.stop()
      this.visible = false
      clearTimeout(this.pollTimer)
      clearInterval(this.countdown)
      this.device = ''
    },
    clearPreview () {
      this.pythonVisible = false
      this.sourceId = this.signalId = null
      this.preview = null
      this.version = this.output = ''
    },
    select (name) {
      this.stop()
      this.clearPreview()
      this.error = this.repository = this.message = this.branch = this.draft = ''
      this.name = name
      this.status = {}
      if (name) this.run('status')
    },
    apply () {
      this.$emit('import', this.preview.code)
      this.close()
    },
    async savePreview () {
      if (this.busy || !this.preview || this.signalId) return
      this.busy = true
      this.error = ''
      try {
        if (this.sourceId) {
          this.signalId = await createSignal(this.sourceId, this.sourceName, this.capital, createStrategy)
        } else {
          this.sourceId = await savePython(this.preview.code, this.sourceName, compileScriptSource, createScriptSource)
        }
      } catch (err) {
        const key = err.response?.data?.msg || err.message
        this.error = this.$te(key) ? this.$t(key) : key || this.$t('failed')
      } finally {
        this.busy = false
      }
    },
    verifyDevice () {
      if (navigator.clipboard) navigator.clipboard.writeText(this.device).catch(() => {})
      window.open('https://github.com/login/device', '_blank', 'noopener,noreferrer')
    },
    count (expires) {
      clearInterval(this.countdown)
      if (!this.visible || !expires) return
      const deadline = Date.now() + expires * 1000
      this.left = expires
      this.countdown = setInterval(() => {
        this.left = Math.max(0, Math.ceil((deadline - Date.now()) / 1000))
        if (!this.left) {
          clearInterval(this.countdown)
          clearTimeout(this.pollTimer)
          this.device = this.login = ''
          this.connected = false
          this.error = this.$t('expired')
        }
      }, 1000)
    },
    async request (data) {
      const response = await fetch(api, {
        method: 'POST',
        headers: { Authorization: 'Bearer ' + this.$store.getters.token, 'Content-Type': 'application/json' },
        body: JSON.stringify(data)
      })
      if (!response.ok) throw new Error('failed')
      const result = await response.json()
      if (result.error) throw new Error(result.error)
      return result
    },
    async run (action) {
      if (this.busy) return
      this.busy = true
      this.error = ''
      try {
        const name = this.name || this.draft
        const params = { action, name, repository: this.repository, branch: this.branch, message: this.message, path: this.path }
        if (action === 'write') Object.assign(params, { version: this.version, code: this.code })
        const data = await this.request(params)
        if (action === 'list') {
          this.projects = data.projects
          this.connected = data.connected
          this.configured = data.configured
          this.login = data.login
          this.count(data.expires)
          this.allowed = true
        } else if (action === 'authorize' || action === 'poll') {
          if (data.connected) {
            this.login = data.login
            this.count(data.expires)
            if (this.visible) this.$message.success(this.$t('bound', { login: data.login }))
            this.connected = true
            this.device = ''
          } else if (this.visible) {
            if (data.code) this.count(data.expires)
            this.device = data.code || this.device
            this.schedulePoll(data.interval)
          }
        } else if (action === 'disconnect') {
          clearTimeout(this.pollTimer)
          clearInterval(this.countdown)
          this.device = this.login = ''
          this.connected = false
        } else if (action === 'read' || action === 'revision') {
          this.clearPreview()
          this.sourceName = name
          this.preview = data
          this.version = data.version || ''
        } else {
          this.clearPreview()
          if (action === 'clone' || action === 'init') {
            this.name = name
            this.projects.push(name)
          }
          if (action === 'commit') this.message = ''
          if (action === 'write') this.version = data.version
          this.status = data.changes !== undefined ? data : await this.request({ action: 'status', name })
          this.output = data.output || ''
          if (action !== 'status' && !this.output) this.$message.success(this.$t('done'))
        }
      } catch (err) {
        if (action === 'poll') {
          if (err.message === 'busy' && this.visible) return this.schedulePoll(2)
          this.device = ''
          clearInterval(this.countdown)
        }
        if (action === 'read' || action === 'revision') this.clearPreview()
        this.error = this.$te(err.message) ? this.$t(err.message) : (err.message === 'operation_failed' || err instanceof TypeError ? this.$t('failed') : err.message)
      } finally {
        this.busy = false
      }
    },
    schedulePoll (seconds) {
      clearTimeout(this.pollTimer)
      this.pollTimer = setTimeout(() => this.busy ? this.schedulePoll(1) : this.run('poll'), seconds * 1000)
    },
    async start () {
      this.terminal = true
      await this.$nextTick()
      if (!this.$refs.shell || !this.terminal) return
      const term = new Terminal({ cursorBlink: true, fontSize: 13, scrollback: 3000 })
      const fit = new FitAddon()
      term.loadAddon(fit)
      term.open(this.$refs.shell)
      this.term = term
      const ws = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + api + 'terminal/' + this.name)
      this.socket = ws
      ws.binaryType = 'arraybuffer'
      ws.onopen = () => {
        ws.send('Bearer ' + this.$store.getters.token)
        let dimensions
        this.observer = new ResizeObserver(() => {
          fit.fit()
          const next = JSON.stringify([term.rows, term.cols])
          if (ws.readyState === 1 && dimensions !== next) ws.send(next)
          dimensions = next
        })
        this.observer.observe(this.$refs.shell)
        term.focus()
      }
      ws.onmessage = event => term.write(new Uint8Array(event.data))
      ws.onclose = () => term.writeln('\r\n' + this.$t('closed'))
      term.onData(text => { if (ws.readyState === 1) ws.send(new TextEncoder().encode(text)) })
    },
    stop () {
      if (this.observer) this.observer.disconnect()
      if (this.socket) {
        this.socket.onopen = this.socket.onmessage = this.socket.onclose = null
        this.socket.close()
      }
      if (this.term) this.term.dispose()
      this.socket = this.term = null
      this.terminal = false
    }
  }
}
</script>

<style scoped>
.binding { display:grid; gap:10px; padding:14px; border:1px solid rgba(128,148,170,.35); border-radius:8px; }
.binding code { font-size:18px; letter-spacing:2px; }
.projects { display: grid; gap: 12px; grid-template-columns: minmax(0, 1fr); }
.line { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.line > .ant-input, .line > .ant-select { flex: 1 1 180px; min-width: 0; }
pre, .console { padding: 12px; border-radius: 6px; background: #121923; color: #e2e9f2; }
pre { margin: 0; overflow: auto; max-height: 260px; }
.changes { max-height: 115px; }
.console { min-height: 0; max-height: 320px; height: 320px; overflow: hidden; padding: 0; }
code { overflow-wrap: anywhere; }
p, small { margin: 0; opacity: 0.76; }
</style>

<style>
.qd-project-dark .ant-drawer-content,
.qd-project-dark .ant-drawer-header {
  background: #141414;
  border-color: #303030;
}
.qd-project-dark .ant-drawer-title,
.qd-project-dark .ant-drawer-close,
.qd-project-dark .projects {
  color: #e0e0e0;
}
.qd-project-dark .projects .ant-btn:not(.ant-btn-primary) {
  background: #202020;
  border-color: #373737;
  color: #dedede;
}
.qd-project-dark .projects .ant-btn:not(:disabled):hover {
  border-color: #1890ff;
  color: #69b9ff;
}
.qd-project-dark .projects .ant-btn:disabled {
  color: #878787;
  background: #191919;
}
.qd-project-dark .projects .ant-input::placeholder {
  color: #929292;
}
</style>
