import { rewriteEmbedUrl } from '../../src/community/betterEmbeds';

describe('rewriteEmbedUrl', () => {
    it.each([
        [
            'https://x.com/user/status/123?ref=share',
            'https://fixupx.com/user/status/123?ref=share',
        ],
        [
            'https://twitter.com/user/status/123',
            'https://fxtwitter.com/user/status/123',
        ],
        [
            'https://bsky.app/profile/user/post/abc',
            'https://fxbsky.app/profile/user/post/abc',
        ],
        [
            'https://instagram.com/p/abc?img_index=2',
            'https://embeds.now/instagram.com/p/abc?img_index=2',
        ],
        [
            'https://tiktok.com/@user/video/123',
            'https://embeds.now/tiktok.com/@user/video/123',
        ],
        ['https://vm.tiktok.com/abc', 'https://embeds.now/vm.tiktok.com/abc'],
        ['https://vt.tiktok.com/abc', 'https://embeds.now/vt.tiktok.com/abc'],
        [
            'https://reddit.com/r/test/comments/123',
            'https://embeds.now/reddit.com/r/test/comments/123',
        ],
        ['https://redd.it/abc', 'https://embeds.now/redd.it/abc'],
        [
            'https://facebook.com/reel/123',
            'https://embeds.now/facebook.com/reel/123',
        ],
        ['https://fb.watch/abc', 'https://embeds.now/fb.watch/abc'],
        [
            'https://threads.com/@user/post/abc',
            'https://embeds.now/threads.com/@user/post/abc',
        ],
        [
            'https://threads.net/@user/post/abc',
            'https://embeds.now/threads.net/@user/post/abc',
        ],
        [
            'https://mastodon.social/@user/123',
            'https://embeds.now/mastodon.social/@user/123',
        ],
        [
            'https://pinterest.com/pin/123',
            'https://embeds.now/pinterest.com/pin/123',
        ],
        ['https://pin.it/abc', 'https://embeds.now/pin.it/abc'],
        [
            'https://linkedin.com/posts/user_123',
            'https://embeds.now/linkedin.com/posts/user_123',
        ],
        ['https://lnkd.in/abc', 'https://embeds.now/lnkd.in/abc'],
        [
            'https://tumblr.com/user/123',
            'https://embeds.now/tumblr.com/user/123',
        ],
        [
            'https://youtube.com/post/123',
            'https://embeds.now/youtube.com/post/123',
        ],
        [
            'https://open.spotify.com/track/123',
            'https://embeds.now/open.spotify.com/track/123',
        ],
        ['https://spotify.link/abc', 'https://embeds.now/spotify.link/abc'],
        [
            'https://www.instagram.com/reel/abc',
            'https://embeds.now/instagram.com/reel/abc',
        ],
        [
            'https://myblog.tumblr.com/post/123',
            'https://embeds.now/myblog.tumblr.com/post/123',
        ],
    ])('rewrites %s to its embed service', (source, expected) => {
        expect(rewriteEmbedUrl(source)).toBe(expected);
    });

    it.each([
        'https://example.com/post/123',
        'https://youtube.com.evil.example/watch?v=123',
        'ftp://x.com/user/status/123',
        'not a URL',
    ])('leaves unsupported URL unchanged: %s', (source) => {
        expect(rewriteEmbedUrl(source)).toBeNull();
    });
});
