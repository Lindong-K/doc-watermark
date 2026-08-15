// 文档水印插件 · Host 半区
// 注册动态工具 watermark_document：调用同目录（或工作区根目录）的 wm_engine.py
// （Python 水印引擎，依赖 reportlab/pypdf/pillow/pypdfium2/python-docx）。
// 引擎经 stdin 传入、配置经环境变量 WM_CONFIG 传入，全程不落盘临时文件。
return {
  apply(ctx) {
    const ENGINE_NAME = 'wm_engine.py';

    function dirOf(p) {
      const s = String(p).replace(/\\/g, '/');
      const i = s.lastIndexOf('/');
      return i < 0 ? '.' : s.slice(0, i);
    }

    function joinPath(dir, name) {
      return dir.replace(/\//g, '\\') + '\\' + name;
    }

    async function readText(path) {
      const fs = ctx.get('fs');
      if (!fs) return null;
      try {
        const t = await fs.resolve(path);
        const info = await fs.stat(t);
        if (!info) return null;
        return await fs.readText(t);
      } catch (e) {
        return null;
      }
    }

    async function locateEngine(srcPath) {
      // 候选位置（按顺序）：
      //   1) 目标文档同目录
      //   2) 目标文档同目录下的 doc-watermark/
      //   3) 工作区根目录
      //   4) 工作区根目录下的 doc-watermark/
      const candidates = [];
      const docDir = dirOf(srcPath);
      candidates.push(joinPath(docDir, ENGINE_NAME));
      candidates.push(joinPath(docDir, 'doc-watermark', ENGINE_NAME));
      const sp = ctx.get('sandboxPolicy');
      if (sp && sp.workspaceRoot) {
        candidates.push(joinPath(sp.workspaceRoot, ENGINE_NAME));
        candidates.push(joinPath(sp.workspaceRoot, 'doc-watermark', ENGINE_NAME));
      }
      for (const path of candidates) {
        const src = await readText(path);
        if (src !== null && src.length > 500) return src;
      }
      return null;
    }

    async function runWatermark(args, exec) {
      const sub = ctx.get('subprocess');
      if (!sub) {
        return { ok: false, error: '运行环境未挂载 subprocess 服务，无法调用 Python 水印引擎' };
      }
      const filePath = String(args.file_path || '').trim();
      if (!filePath) return { ok: false, error: '缺少必填参数 file_path' };

      const engineSource = await locateEngine(filePath);
      if (!engineSource) {
        return {
          ok: false,
          error: '未找到水印引擎脚本 wm_engine.py（应在文档同目录、同目录下的 doc-watermark/、或工作区根目录）。请先放置该脚本（Python 依赖: reportlab pypdf pillow pypdfium2 python-docx）'
        };
      }

      const config = {
        src: filePath,
        watermark_text: (typeof args.watermark_text === 'string' && args.watermark_text) ? args.watermark_text : 'DeepSeek AI · 原创',
        position: (typeof args.position === 'string' && args.position) ? args.position : 'left_vertical+bottom_right',
        color: (typeof args.color === 'string' && args.color) ? args.color : '#0969DA',
        opacity: typeof args.opacity === 'number' ? args.opacity : null,
        font_size: typeof args.font_size === 'number' ? args.font_size : null,
        font: (typeof args.font === 'string' && args.font) ? args.font : null,
        verify: args.verify !== false
      };
      if (typeof args.output_path === 'string' && args.output_path) {
        config.dst = args.output_path;
      }

      let py = 'python';
      try {
        py = await sub.resolveExecutable('python');
      } catch (e) {
        // 保持字面量 'python'，交给 PATH
      }

      const handle = sub.spawn({
        argv: [py, '-X', 'utf8', '-'],
        cwd: dirOf(filePath),
        env: { WM_CONFIG: JSON.stringify(config) },
        stdio: {
          stdin: { data: engineSource },
          stdout: { maxBytes: 8 * 1024 * 1024 },
          stderr: { maxBytes: 2 * 1024 * 1024 }
        },
        graceMs: 5000,
        signal: exec.signal
      });

      let outcome;
      try {
        outcome = await handle.done;
      } catch (e) {
        return { ok: false, error: '启动 Python 失败: ' + String((e && e.message) || e) };
      }

      let stdout = '';
      let stderr = '';
      try {
        if (handle.collected && handle.collected.stdout) stdout = handle.collected.stdout.readFrom(0).text;
      } catch (e) { /* ignore */ }
      try {
        if (handle.collected && handle.collected.stderr) stderr = handle.collected.stderr.readFrom(0).text;
      } catch (e) { /* ignore */ }

      if (outcome.exitCode !== 0) {
        return {
          ok: false,
          error: '水印引擎退出码 ' + String(outcome.exitCode) + (stderr ? '：' + stderr.slice(0, 600) : '')
        };
      }

      const trimmed = String(stdout || '').trim();
      let report = null;
      const lines = trimmed.split('\n').filter(Boolean);
      for (let i = lines.length - 1; i >= 0; i--) {
        try { report = JSON.parse(lines[i]); break; } catch (e2) { /* try next line */ }
      }
      if (!report) {
        return { ok: false, error: '水印引擎输出无法解析: ' + trimmed.slice(0, 400) };
      }
      return report;
    }

    const tool = harness.defineTool({
      name: 'watermark_document',
      description: '给文档添加专业、不干扰阅读的水印（支持 .pdf / .html / .docx / .txt / .md）并自动验证。PDF 用 reportlab+pypdf 在页边距绘制（左侧竖排整段旋转 90° + 右下角小字，默认 32% 透明度），DOCX 用 Word 原生 VML 页眉水印（正文层之下），HTML 用 CSS 屏幕水印（内容层之上、打印时隐藏），TXT/MD 加页眉页脚署名行。PDF 默认执行逐页渲染 diff 验证：断言所有差异像素位于页边距、正文区 0 差异。',
      parameters: {
        type: 'object',
        properties: {
          file_path: { type: 'string', description: '要加水印的文档绝对路径' },
          watermark_text: { type: 'string', description: '水印文字，默认 "DeepSeek AI · 原创"' },
          position: {
            type: 'string',
            enum: ['left_vertical', 'bottom_right', 'left_vertical+bottom_right', 'center_diagonal', 'header_footer'],
            description: '水印位置。默认 left_vertical+bottom_right（只进页边距，绝不压正文）；center_diagonal 为覆盖式（透明度强制 ≤6%，绘于内容层之下）'
          },
          color: { type: 'string', description: '十六进制颜色，默认 #0969DA' },
          opacity: { type: 'number', description: '透明度 0-1。页边水印默认 0.32；center_diagonal 默认 0.05、上限 0.06' },
          font_size: { type: 'number', description: '字体大小（PDF 单位 pt；按格式自适应，一般可不填）' },
          font: { type: 'string', description: '字体名（PDF 中文默认 STSong-Light，西文默认 Helvetica）' },
          output_path: { type: 'string', description: '可选：自定义输出路径；缺省为源文件同目录 *_wm.扩展名，被占用时自动改用 *_wm2' },
          verify: { type: 'boolean', description: 'PDF 是否执行逐页渲染 diff 验证，默认 true' }
        },
        required: ['file_path']
      },
      output: {
        schema: {
          type: 'object',
          additionalProperties: true,
          properties: {
            ok: { type: 'boolean', required: true },
            format: { type: 'string' },
            src: { type: 'string' },
            dst: { type: 'string' },
            warnings: { type: 'array', items: { type: 'string' } },
            markdown: { type: 'string' },
            error: { type: 'string' },
            verify: { type: 'object', additionalProperties: true }
          }
        },
        render(args, value) {
          const text = (value && typeof value.markdown === 'string' && value.markdown)
            ? value.markdown
            : JSON.stringify(value, null, 2);
          return [{ type: 'text', text }];
        }
      },
      async execute(args, exec) {
        try {
          return await runWatermark(args, exec);
        } catch (e) {
          return { ok: false, error: String((e && e.message) || e) };
        }
      }
    });

    harness.registerTool(ctx, tool);
  }
};
