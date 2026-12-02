(function () {
  'use strict';

  const root = document.documentElement;
  const themes = { original: '知序原版', 'anu-light': 'AnuPpuccin · 浅色', 'anu-dark': 'AnuPpuccin · 深色' };
  const preferencesKey = 'zhixu.workspace.appearance';
  const maxAudioBytes = 45 * 1024 * 1024;
  const icons = {
    chat: 'M21 11.5a8.5 8.5 0 0 1-8.5 8.5 9.6 9.6 0 0 1-3.5-.7L4 21l1.7-5A8.5 8.5 0 1 1 21 11.5Z',
    library: 'M4 6V4a1 1 0 0 1 1-1h14v17H5a2 2 0 1 1 0-4h14M8 7h7m-7 4h5',
    map: 'M12 8v3m-6 5v-4h12v4M9 3h6v5H9zM3 16h6v5H3zm12 0h6v5h-6z',
    notes: 'M5 3h10l4 4v14H5zM15 3v5h4M8 12h8m-8 4h6',
    assignment: 'M9 4H6v17h12V4h-3m-6-1h6v4H9zm0 9h6m-6 4h6',
    settings: 'M4 7h16M4 17h16M8 4v6m8 4v6',
    feedback: 'M4 4h16v12H9l-5 4zM12 7v3m0 3h.01'
  };
  const actions = [
    ['chat', '对话'], ['library', '知识库'], ['map', '思维导图'], ['notes', '学霸笔记'],
    ['assignment', '作业'], ['settings', '设置'], ['feedback', '反馈问题']
  ];
  const uploadStatuses = {
    uploading: '待上传', queued: '排队中', processing: '转写中', completed: '已完成', failed: '失败'
  };
  const jobErrors = {
    audio_too_long: '录音超过 90 分钟，请分段后重新上传。',
    audio_invalid_file: '无法读取此录音。请选择有效的 MP3、M4A 或 WAV 文件。',
    audio_no_speech: '没有识别到语音。请检查录音内容。',
    audio_model_unavailable: '本地识别模型暂不可用。请安装转写依赖，首次下载模型时请检查网络。',
    audio_source_missing: '找不到本机的录音副本，请重新上传。',
    audio_size_mismatch: '文件上传不完整，请重新上传。',
    audio_upload_expired: '上传已过期，请重新选择录音。',
    audio_worker_interrupted: '转写多次中断，请重新上传。',
    audio_result_expired: '此转写结果已过保留期限。'
  };

  function readLocal(key) {
    try { return JSON.parse(localStorage.getItem(key)); } catch (_) { return null; }
  }

  function writeLocal(key, value) {
    try { localStorage.setItem(key, JSON.stringify(value)); } catch (_) { /* storage is optional */ }
  }

  const stored = readLocal(preferencesKey) || {};
  const appearance = {
    theme: Object.hasOwn(themes, stored.theme) ? stored.theme : 'original',
    ribbon: stored.ribbon !== false
  };
  let hooks;
  let features = {};
  let accountId = '';
  let audio;
  let feedback;
  let tusScript;

  function applyAppearance() {
    root.dataset.workspaceTheme = appearance.theme;
    root.dataset.workspaceRibbon = appearance.ribbon ? 'visible' : 'hidden';
  }
  applyAppearance();

  function icon(action) {
    return '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"'
      + ' stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="' + icons[action] + '"/></svg>';
  }

  function actionButtons(labels) {
    return actions.map(([action, label]) =>
      '<button type="button" data-workspace-action="' + action + '" aria-label="' + label + '" title="' + label + '"'
      + (action === 'feedback' ? ' hidden' : '') + '>' + icon(action) + (labels ? label : '') + '</button>'
    ).join('');
  }

  function mount(callbacks) {
    if (hooks) return;
    const shell = document.querySelector('.app');
    const topbar = shell?.querySelector('.topbar-right');
    const body = shell?.querySelector('.app-body');
    if (!topbar || !body) return;
    hooks = callbacks;
    body.insertAdjacentHTML('afterbegin', '<nav class="workspace-ribbon" aria-label="功能区">' + actionButtons(false) + '</nav>');
    topbar.insertAdjacentHTML('afterbegin',
      '<details class="workspace-menu" id="workspaceMenu"><summary class="btn btn-outline btn-sm">'
      + '<span class="workspace-appearance-label">外观</span><span class="workspace-menu-label">功能与外观</span></summary>'
      + '<div class="workspace-menu-panel"><fieldset class="workspace-theme-options"><legend>主题</legend>'
      + Object.entries(themes).map(([id, label]) =>
        '<label><input type="radio" name="workspace-theme" value="' + id + '">' + label + '</label>').join('')
      + '</fieldset><label><input type="checkbox" id="workspaceRibbonToggle">显示功能区</label>'
      + '<nav class="workspace-menu-navigation" aria-label="工作台功能">' + actionButtons(true) + '</nav></div></details>'
    );
    const menu = document.querySelector('#workspaceMenu');
    menu.querySelector('input[value="' + appearance.theme + '"]').checked = true;
    menu.querySelector('#workspaceRibbonToggle').checked = appearance.ribbon;
    menu.addEventListener('change', event => {
      if (event.target.name === 'workspace-theme') appearance.theme = event.target.value;
      else if (event.target.id === 'workspaceRibbonToggle') appearance.ribbon = event.target.checked;
      else return;
      applyAppearance();
      writeLocal(preferencesKey, appearance);
    });
    shell.addEventListener('click', event => {
      const action = event.target.closest('[data-workspace-action]')?.dataset.workspaceAction;
      if (!action) return;
      const opener = menu.contains(event.target) ? menu.querySelector('summary') : event.target.closest('button');
      menu.open = false;
      if (action === 'feedback') openFeedback(opener);
      else hooks.navigate(action);
    });
    document.addEventListener('click', event => { if (!menu.contains(event.target)) menu.open = false; });
    menu.addEventListener('keydown', event => {
      if (event.key === 'Escape' && menu.open) {
        event.stopPropagation();
        menu.open = false;
        menu.querySelector('summary').focus();
      }
    });
    shell.classList.add('workspace-ready');
    refreshActions();
  }

  function refreshActions(view = hooks?.currentView()) {
    document.querySelectorAll('[data-workspace-action]').forEach(button => {
      const action = button.dataset.workspaceAction;
      if (action === 'feedback') button.hidden = !features.feedback;
      if (action === 'settings') button.hidden = !hooks?.canManageSettings();
      if (action === view) button.setAttribute('aria-current', 'page');
      else button.removeAttribute('aria-current');
    });
  }

  function setFeatures(newFeatures, id) {
    features = newFeatures || {};
    accountId = id || '';
    refreshActions();
  }

  function createDialog(title, html, css = '') {
    const dialog = document.createElement('dialog');
    dialog.className = 'workspace-dialog ' + css;
    const label = css ? 'workspaceAudioTitle' : 'workspaceFeedbackTitle';
    dialog.setAttribute('aria-labelledby', label);
    dialog.innerHTML = '<header class="workspace-dialog-heading"><h2 id="' + label + '">' + title + '</h2>'
      + '<button type="button" class="icon-btn" aria-label="关闭" data-dialog-close>×</button></header>' + html;
    dialog.querySelector('[data-dialog-close]').addEventListener('click', () => dialog.close());
    document.body.append(dialog);
    return dialog;
  }

  function showStatus(element, message, error = false) {
    element.textContent = message;
    element.toggleAttribute('data-error', error);
  }

  function openFeedback(opener) {
    if (!features.feedback) return;
    if (!feedback) {
      const dialog = createDialog('反馈问题',
        '<form><label for="workspaceFeedbackText">问题描述</label>'
        + '<textarea id="workspaceFeedbackText" rows="6" maxlength="4000" required autofocus'
        + ' placeholder="你当时在做什么？哪里出了问题？"></textarea>'
        + '<p role="status"></p><div class="workspace-dialog-actions">'
        + '<button class="btn btn-primary" type="submit">提交给开发人员</button></div></form>');
      const input = dialog.querySelector('textarea');
      const status = dialog.querySelector('[role="status"]');
      const submit = dialog.querySelector('[type="submit"]');
      let requestId;
      let attemptedMessage;
      dialog.querySelector('form').addEventListener('submit', async event => {
        event.preventDefault();
        if (submit.disabled) return;
        const message = input.value.trim();
        if (!message) {
          showStatus(status, '请输入问题描述。', true);
          input.focus();
          return;
        }
        if (attemptedMessage !== message) requestId = crypto.randomUUID();
        attemptedMessage = message;
        submit.disabled = true;
        input.readOnly = true;
        showStatus(status, '正在发送…');
        try {
          const result = await hooks.post('/feedback', { message, request_id: requestId });
          if (!result.feedback_id) throw new Error('服务未返回反馈编号，请重试。');
          input.value = '';
          attemptedMessage = undefined;
          showStatus(status, '已收到反馈 · ' + result.feedback_id);
        } catch (error) {
          showStatus(status, hooks.error(error), true);
        } finally {
          submit.disabled = false;
          input.readOnly = false;
        }
      });
      feedback = dialog;
    }
    feedback.addEventListener('close', () => opener.focus(), { once: true });
    feedback.showModal();
  }

  function loadTus() {
    if (window.tus) return Promise.resolve();
    if (!tusScript) {
      tusScript = new Promise((resolve, reject) => {
        const script = document.createElement('script');
        script.src = '/vendor/tus/tus.min.js';
        script.onload = resolve;
        script.onerror = () => {
          tusScript = null;
          script.remove();
          reject(new Error('无法加载上传组件，请重试。'));
        };
        document.head.append(script);
      });
    }
    return tusScript;
  }

  function uploadAudio(file, job, info, onProgress) {
    return new Promise((resolve, reject) => {
      const upload = new window.tus.Upload(file, {
        endpoint: info.endpoint,
        headers: { 'x-signature': info.token },
        metadata: { bucketName: info.bucket, objectName: info.object, contentType: info.content_type },
        chunkSize: 6 * 1024 * 1024,
        retryDelays: [0, 1000, 3000, 5000],
        onError: reject,
        onProgress,
        onSuccess: resolve,
        removeFingerprintOnSuccess: true,
        fingerprint: async () => 'zhixu-audio:' + job.id + ':' + file.lastModified
      });
      upload.findPreviousUploads().then(previous => {
        const origin = new URL(info.endpoint).origin;
        const resumable = previous.find(item => {
          try { return new URL(item.uploadUrl, info.endpoint).origin === origin; } catch (_) { return false; }
        });
        if (resumable) upload.resumeFromPreviousUpload(resumable);
        upload.start();
      }).catch(reject);
    });
  }

  function buildAudioDialog() {
    const destination = features.transcription_upload === 'direct'
      ? '录音在本机转写，处理后清理上传的副本。首次使用可能需要联网下载识别模型。'
      : '录音会上传到知序的私有存储，转写后清理。';
    const dialog = createDialog('上传录音转文字',
      '<div class="workspace-audio-body">'
      + '<p class="workspace-dialog-hint">MP3、M4A 或 WAV，最长 90 分钟，最大 45 MiB。' + destination + '</p>'
      + '<form class="workspace-audio-upload"><label for="workspaceAudioFile">录音文件</label>'
      + '<input id="workspaceAudioFile" type="file" accept=".mp3,.m4a,.wav" required>'
      + '<button class="btn btn-primary" type="submit">开始上传</button></form>'
      + '<progress aria-label="上传进度" hidden></progress><p role="status"></p>'
      + '<label for="workspaceAudioJobs" hidden>转写任务</label><select id="workspaceAudioJobs" hidden></select>'
      + '<div class="workspace-audio-body" data-audio-result hidden>'
      + '<label for="workspaceAudioText">转写结果</label><textarea id="workspaceAudioText" rows="9"></textarea>'
      + '<details class="workspace-audio-segments"><summary>时间戳</summary><ol></ol></details>'
      + '<p class="workspace-dialog-hint">摘要最多接收 40,000 字。长录音可在结果中选取片段。</p>'
      + '<div class="workspace-dialog-actions"><button type="button" class="btn btn-outline" data-audio-copy>复制</button>'
      + '<button type="button" class="btn btn-outline" data-audio-download>下载 TXT</button>'
      + '<button type="button" class="btn btn-outline" data-audio-summary>AI 回忆摘要</button>'
      + '<button type="button" class="btn btn-primary" data-audio-insert>插入笔记</button></div></div></div>',
      'workspace-audio-dialog');
    const form = dialog.querySelector('form');
    const view = {
      dialog, form, file: form.querySelector('input'), submit: form.querySelector('button'),
      status: dialog.querySelector('[role="status"]'), progress: dialog.querySelector('progress'),
      jobs: dialog.querySelector('select'), result: dialog.querySelector('[data-audio-result]'),
      text: dialog.querySelector('textarea'), list: dialog.querySelector('ol'),
      id: '', timer: 0, loadingJobs: 0, shown: '', active: false, resume: null, name: ''
    };
    form.addEventListener('submit', event => {
      event.preventDefault();
      startAudioUpload(view);
    });
    view.jobs.addEventListener('change', () => pickAudioJob(view, view.jobs.value));
    dialog.addEventListener('close', () => {
      clearTimeout(view.timer);
      view.opener?.focus();
    });
    dialog.querySelector('[data-audio-copy]').addEventListener('click', async () => {
      try {
        await navigator.clipboard.writeText(view.text.value);
        showStatus(view.status, '已复制转写文字。');
      } catch (_) {
        view.text.select();
        showStatus(view.status, '请用 Ctrl+C 复制所选文字。');
      }
    });
    dialog.querySelector('[data-audio-download]').addEventListener('click', () => {
      const url = URL.createObjectURL(new Blob([view.text.value], { type: 'text/plain;charset=utf-8' }));
      const link = document.createElement('a');
      link.href = url;
      link.download = view.name.replace(/\.[^.]+$/, '') + ' · 转写.txt';
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    });
    dialog.querySelector('[data-audio-insert]').addEventListener('click', () => {
      const error = hooks.insertTranscript(selectedAudioText(view));
      if (error) showStatus(view.status, error, true);
      else dialog.close();
    });
    dialog.querySelector('[data-audio-summary]').addEventListener('click', () => {
      const text = selectedAudioText(view);
      const error = text.length < 10 ? '请选择至少 10 字的转写内容。'
        : text.length > 40000 ? '请选择一段不超过 40,000 字的内容再试。' : hooks.summarizeTranscript(text);
      if (error) showStatus(view.status, error, true);
      else dialog.close();
    });
    return view;
  }

  function selectedAudioText(view) {
    const { value, selectionStart, selectionEnd } = view.text;
    return (selectionEnd > selectionStart ? value.slice(selectionStart, selectionEnd) : value).trim();
  }

  async function refreshAudioJobs(view) {
    const update = ++view.loadingJobs;
    try {
      const jobs = await hooks.get('/transcriptions');
      if (update !== view.loadingJobs || !view.dialog.open) return;
      const options = jobs.map(job => new Option(job.filename + ' · ' + uploadStatuses[job.status], job.id));
      view.jobs.replaceChildren(...options);
      view.jobs.hidden = view.jobs.previousElementSibling.hidden = !options.length;
      if (options.length && !view.active) pickAudioJob(view, jobs.find(job => job.id === view.id)?.id || jobs[0].id);
    } catch (error) {
      if (view.dialog.open) showStatus(view.status, hooks.error(error), true);
    }
  }

  function pickAudioJob(view, id) {
    clearTimeout(view.timer);
    if (view.id !== id) view.result.hidden = true;
    view.id = view.jobs.value = id;
    pollAudioJob(view, id);
  }

  function formatTimestamp(seconds) {
    const total = Math.floor(seconds);
    return String(Math.floor(total / 60)).padStart(2, '0') + ':' + String(total % 60).padStart(2, '0');
  }

  async function pollAudioJob(view, id) {
    let repeat = false;
    try {
      const job = await hooks.get('/transcriptions/' + encodeURIComponent(id));
      if (view.id !== id || !view.dialog.open || view.active) return;
      const option = Array.from(view.jobs.options).find(item => item.value === id);
      if (option) option.textContent = job.filename + ' · ' + uploadStatuses[job.status];
      if (job.status === 'completed') {
        if (view.shown !== id) {
          view.shown = id;
          view.name = job.filename;
          view.text.value = job.text || '';
          view.list.replaceChildren(...(job.segments || []).map(segment => {
            const li = document.createElement('li');
            li.textContent = formatTimestamp(segment.start) + '  ' + segment.text;
            return li;
          }));
        }
        view.result.hidden = false;
        showStatus(view.status, '转写完成，可以校对或写入笔记。');
      } else if (job.status === 'failed') {
        view.result.hidden = true;
        showStatus(view.status, jobErrors[job.error_code] || '转写失败，请重新上传录音。', true);
      } else {
        view.result.hidden = true;
        repeat = ['queued', 'processing'].includes(job.status);
        showStatus(view.status, job.status === 'uploading' ? '重新选择原文件即可继续上传。'
          : job.status === 'queued' ? '录音已上传，正在排队。' : '正在转写，稍后可以回来查看结果。');
      }
    } catch (error) {
      if (view.id !== id || !view.dialog.open) return;
      showStatus(view.status, hooks.error(error), true);
      repeat = error.code !== 'transcription_not_found';
    }
    if (repeat && view.id === id && view.dialog.open) view.timer = setTimeout(() => pollAudioJob(view, id), 4500);
  }

  async function uploadCloudRecording(view, file) {
    const localKey = 'zhixu.audio.resume.' + accountId;
    const previous = view.resume || readLocal(localKey);
    const match = previous?.name === file.name && previous.size === file.size && previous.modified === file.lastModified;
    const payload = { filename: file.name, size_bytes: file.size };
    if (match) payload.id = previous.id;
    try {
      await loadTus();
      let ticket;
      try {
        ticket = await hooks.post('/transcriptions', payload);
      } catch (error) {
        if (!payload.id || !['audio_upload_expired', 'transcription_not_found'].includes(error.code)) throw error;
        delete payload.id;
        ticket = await hooks.post('/transcriptions', payload);
      }
      const id = view.id = ticket.job.id;
      const complete = () => hooks.post('/transcriptions/' + encodeURIComponent(id) + '/complete-upload', {});
      if (ticket.upload) {
        view.resume = { id, name: file.name, size: file.size, modified: file.lastModified };
        writeLocal(localKey, view.resume);
        let alreadyUploaded = false;
        if (payload.id) {
          try {
            await complete();
            alreadyUploaded = true;
          } catch (error) {
            if (error.code !== 'audio_upload_incomplete') throw error;
          }
        }
        if (!alreadyUploaded) {
          view.progress.value = 0;
          view.progress.max = file.size;
          view.progress.hidden = false;
          showStatus(view.status, '正在上传录音…');
          await uploadAudio(file, ticket.job, ticket.upload, sent => { view.progress.value = sent; });
          await complete();
        }
      }
      view.resume = null;
      writeLocal(localKey, null);
    } catch (error) {
      if (['audio_upload_conflict', 'audio_upload_expired'].includes(error.code)) {
        view.resume = null;
        writeLocal(localKey, null);
      }
      throw error;
    }
  }

  async function uploadLocalRecording(view, file) {
    const form = new FormData();
    form.append('file', file);
    view.progress.removeAttribute('value');
    view.progress.hidden = false;
    showStatus(view.status, '正在上传录音到本机…');
    const job = await hooks.postForm('/transcriptions/file', form);
    view.id = job.id;
  }

  async function startAudioUpload(view) {
    if (view.active) return;
    const file = view.file.files[0];
    if (!file || !/\.(mp3|m4a|wav)$/i.test(file.name) || !file.size || file.size > maxAudioBytes) {
      showStatus(view.status, '请选择非空且不超过 45 MiB 的 MP3、M4A 或 WAV 文件。', true);
      return;
    }
    view.active = view.submit.disabled = view.file.disabled = view.jobs.disabled = true;
    view.result.hidden = true;
    clearTimeout(view.timer);
    showStatus(view.status, '正在准备上传…');
    let submitted = false;
    try {
      if (features.transcription_upload === 'direct') await uploadLocalRecording(view, file);
      else await uploadCloudRecording(view, file);
      view.form.reset();
      showStatus(view.status, '录音已提交，正在获取转写状态…');
      submitted = true;
    } catch (error) {
      showStatus(view.status, error.originalRequest ? '上传中断，保留原文件并再次开始可续传。' : hooks.error(error), true);
    } finally {
      view.progress.hidden = true;
      view.active = view.submit.disabled = view.file.disabled = view.jobs.disabled = false;
      if (submitted) refreshAudioJobs(view);
    }
  }

  function openAudio() {
    if (!features.transcription) return;
    if (!audio) audio = buildAudioDialog();
    audio.opener = document.activeElement;
    audio.dialog.showModal();
    refreshAudioJobs(audio);
  }

  window.ZhixuWorkspace = { mount, refreshActions, setFeatures, openAudio,
    canTranscribe: () => Boolean(features.transcription) };
})();
