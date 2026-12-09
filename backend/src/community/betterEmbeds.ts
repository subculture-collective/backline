import { Client } from 'discord.js';

import { moduleRegistry } from '../modules/registry';

const directReplacements: Record<string, string> = {
    'x.com': 'fixupx.com',
    'twitter.com': 'fxtwitter.com',
    'bsky.app': 'fxbsky.app',
};

const embedsNowHosts = new Set([
    'instagram.com',
    'tiktok.com',
    'vm.tiktok.com',
    'vt.tiktok.com',
    'reddit.com',
    'redd.it',
    'facebook.com',
    'fb.watch',
    'threads.com',
    'threads.net',
    'mastodon.social',
    'pinterest.com',
    'pin.it',
    'linkedin.com',
    'lnkd.in',
    'tumblr.com',
    'youtube.com',
    'open.spotify.com',
    'spotify.link',
]);

export function rewriteEmbedUrl(value: string): string | null {
    try {
        const url = new URL(value);
        if (url.protocol !== 'http:' && url.protocol !== 'https:') return null;
        const host = url.hostname.toLowerCase().replace(/^www\./, '');
        const directReplacement = directReplacements[host];
        if (directReplacement) {
            url.hostname = directReplacement;
            return url.toString();
        }
        if (host.endsWith('.tumblr.com') || embedsNowHosts.has(host)) {
            return `https://embeds.now/${host}${url.pathname}${url.search}${url.hash}`;
        }
        return null;
    } catch {
        return null;
    }
}

export function registerBetterEmbedEvents(client: Client): void {
    client.on('messageCreate', (message) => {
        if (!message.guildId || message.author.bot || !message.content) return;
        const links = [...message.content.matchAll(/https?:\/\/[^\s<>]+/gi)]
            .map(([value]) => rewriteEmbedUrl(value.replace(/[),.!?]+$/, '')))
            .filter((value): value is string => value !== null);
        const uniqueLinks = [...new Set(links)];
        if (!uniqueLinks.length) return;

        void moduleRegistry.dispatch(
            message.guildId,
            'better-embeds',
            async () => {
                await message.reply({
                    content: uniqueLinks.join('\n'),
                    allowedMentions: { repliedUser: false },
                });
            }
        );
    });
}
