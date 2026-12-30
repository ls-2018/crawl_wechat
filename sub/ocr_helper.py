# -*- coding: utf-8 -*-
"""独立 Vision OCR 子进程入口。

主程序二进制经证书重签后，Vision 的神经网络引擎服务会拒绝该客户端
（VNImageRequestHandler.performRequests 返回 False、结果恒为空），
而 runtime/bin/python3.12 原件保留 adhoc linker 签名可正常识别。
因此打包态的 OCR 通过本子进程用原始 runtime 解释器执行，与主二进制
签名解耦。用法：python3.12 ocr_helper.py <image_path>，stdout 输出
JSON 数组 [[text, x0, y0, x1, y1], ...]（图片像素、左上原点）。
"""
import json
import sys

import objc
from Foundation import NSURL
from PIL import Image

objc.loadBundle(
    "Vision", globals(),
    bundle_path="/System/Library/Frameworks/Vision.framework",
)


def main():
    path = sys.argv[1]
    with Image.open(path) as im:
        width, height = im.size
    req = objc.lookUpClass("VNRecognizeTextRequest").alloc().init()
    req.setRecognitionLanguages_(["zh-Hans", "en-US"])
    req.setRecognitionLevel_(0)
    req.setUsesLanguageCorrection_(False)
    handler = objc.lookUpClass("VNImageRequestHandler").alloc() \
        .initWithURL_options_(NSURL.fileURLWithPath_(path), None)
    handler.performRequests_error_([req], None)
    out = []
    for obs in req.results() or []:
        cands = obs.topCandidates_(1)
        if not cands:
            continue
        bb = obs.boundingBox()
        out.append([
            str(cands[0].string()),
            bb.origin.x * width,
            (1.0 - bb.origin.y - bb.size.height) * height,
            (bb.origin.x + bb.size.width) * width,
            (1.0 - bb.origin.y) * height,
        ])
    sys.stdout.write(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
