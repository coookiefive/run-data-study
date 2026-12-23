/*
 * 小程序 / App 会话抽取 hook（Frida）
 *
 *   frida -U -f com.tencent.mm -l session_hook.js --no-pause
 *   frida -U -n com.tencent.mm   -l session_hook.js      # 已在前台时附加
 *
 * 抓的是「键值对写入」这一层：微信小程序 storage、SharedPreferences、MMKV。
 * 命中 token/uid/student_num 之类的键就写一行 JSON 到
 *     /data/local/tmp/lp_session.jsonl
 * 用 `python session_extract.py hook --pull` 把文件拉回来解析。
 */
'use strict';

var OUT = '/data/local/tmp/lp_session.jsonl';
var KEY_RE = /(token|uid|student|card|school|term|course|class|user(num|id)?)/i;
var seen = {};

function nowStr() {
    var d = new Date();
    return d.toISOString();
}

function emit(src, key, val) {
    try {
        if (key === null || key === undefined) return;
        var k = '' + key;
        if (!KEY_RE.test(k)) return;
        var v = '' + val;
        if (v.length < 1 || v.length > 512) return;
        var sig = src + '|' + k + '|' + v;
        if (seen[sig]) return;
        seen[sig] = 1;
        var line = JSON.stringify({ t: nowStr(), src: src, k: k, v: v });
        var fw = Java.use('java.io.FileWriter');
        var w = fw.$new(OUT, true);
        w.write(line + '\n');
        w.close();
        console.log('[lp] ' + line);
    } catch (e) {
        console.log('[lp] emit fail: ' + e);
    }
}

function hookAll(clsName, methodName, argIndexName) {
    try {
        var C = Java.use(clsName);
        var overloads = C[methodName].overloads;
        for (var i = 0; i < overloads.length; i++) {
            (function (ov) {
                ov.implementation = function () {
                    var args = arguments;
                    try {
                        for (var a = 0; a < args.length; a++) {
                            if (typeof args[a] === 'string') {
                                emit(clsName + '.' + methodName, args[a], a + 1 < args.length ? args[a + 1] : '');
                            }
                        }
                    } catch (e) { /* noop */ }
                    return ov.apply(this, args);
                };
            })(overloads[i]);
        }
        console.log('[lp] hooked ' + clsName + '.' + methodName + ' x' + overloads.length);
    } catch (e) {
        console.log('[lp] skip ' + clsName + '.' + methodName + ': ' + e);
    }
}

Java.perform(function () {
    console.log('[lp] session hook ready');

    // 1) SharedPreferences
    hookAll('android.app.SharedPreferencesImpl$EditorImpl', 'putString');
    hookAll('android.app.SharedPreferencesImpl', 'getString');

    // 2) MMKV（微信重度使用）
    try {
        var MM = Java.use('com.tencent.mmkv.MMKV');
        ['encode', 'decodeString', 'getString'].forEach(function (m) {
            if (MM[m]) hookAll('com.tencent.mmkv.MMKV', m);
        });
    } catch (e) {
        console.log('[lp] no MMKV: ' + e);
    }

    // 3) 小程序 storage（类名随版本变化，按特征枚举）
    Java.enumerateLoadedClasses({
        onMatch: function (name) {
            if (!/appbrand/i.test(name)) return;
            if (!/storage|Storage|kv|KV/.test(name)) return;
            ['setItem', 'setStorage', 'setStorageSync', 'put', 'putString'].forEach(function (m) {
                try {
                    var C = Java.use(name);
                    if (C[m]) hookAll(name, m);
                } catch (e) { /* noop */ }
            });
        },
        onComplete: function () {
            console.log('[lp] appbrand storage scan done');
        }
    });

    // 4) 兜底：任何写文件的 JSON 落盘都能被抓到（小程序 storage 常用文件实现）
    try {
        var FOS = Java.use('java.io.FileOutputStream');
        FOS.write.overload('[B').implementation = function (b) {
            try {
                var s = Java.use('java.lang.String').$new(b, 'UTF-8');
                var str = '' + s;
                if (/token/i.test(str) && str.length < 4096) {
                    emit('FileOutputStream.write', 'blob', str);
                }
            } catch (e) { /* noop */ }
            return this.write(b);
        };
        console.log('[lp] hooked FileOutputStream.write');
    } catch (e) {
        console.log('[lp] skip FileOutputStream: ' + e);
    }
});
