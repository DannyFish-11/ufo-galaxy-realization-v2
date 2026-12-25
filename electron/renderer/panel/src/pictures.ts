/**
 * 随一句话发出去的图。
 *
 * 图走 `/chat/stream` 的 `multimodal_context`,跟着那句话一起到模型眼前 —— 不走喂文件那条:那条收的是
 * 文字,图的字节当文字读出来是一屏乱码。
 */

/** 一句话最多带几张。与后端 core/agent/multimodal_messages.py 的 MAX_IMAGES 一致,多了后端也会丢。 */
export const MAX_PICTURES = 4;
/** 再大各家模型也会先缩到差不多这么大再看(后端 MODEL_IMAGE_EDGE)。 */
const EDGE = 1568;

export interface Picture {
  readonly name: string;
  /** `data:image/jpeg;base64,…` */
  readonly url: string;
}

export const isPicture = (f: File): boolean => f.type.startsWith('image/');

/** 读成模型认得的 JPEG。读不出来(坏图、浏览器不认的格式)为 null。 */
export async function toPicture(file: File): Promise<Picture | null> {
  try {
    const bmp = await createImageBitmap(file);
    const k = Math.min(1, EDGE / Math.max(bmp.width, bmp.height));
    const canvas = document.createElement('canvas');
    canvas.width = Math.max(1, Math.round(bmp.width * k));
    canvas.height = Math.max(1, Math.round(bmp.height * k));
    const g = canvas.getContext('2d');
    if (!g) return null;
    g.fillStyle = '#fff'; // JPEG 没有透明:不垫底的话透明处会变成黑的
    g.fillRect(0, 0, canvas.width, canvas.height);
    g.drawImage(bmp, 0, 0, canvas.width, canvas.height);
    bmp.close();
    return { name: file.name, url: canvas.toDataURL('image/jpeg', 0.85) };
  } catch {
    return null;
  }
}

/** 请求体里的那一段;没有图就不带。 */
export function asContext(pictures: readonly Picture[]): Record<string, unknown> {
  if (!pictures.length) return {};
  return {
    multimodal_context: {
      images: pictures.map((p) => ({ mime: 'image/jpeg', data: p.url.slice(p.url.indexOf(',') + 1), source: 'upload' })),
    },
  };
}

/** 文件里的文字。不是文字(PDF、压缩包、图)为 null —— 硬读出来的乱码会被当成你说的话记进对话。 */
export async function readText(file: File): Promise<string | null> {
  const bytes = await file.arrayBuffer();
  for (const code of ['utf-8', 'gb18030']) {
    try {
      const text = new TextDecoder(code, { fatal: true }).decode(bytes);
      return text.includes('\0') || !text.trim() ? null : text;
    } catch {
      /* 不是这种编码,试下一种 */
    }
  }
  return null;
}
