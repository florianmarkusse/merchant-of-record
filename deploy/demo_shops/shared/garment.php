<?php
declare(strict_types=1);

/**
 * Draws a flat picture of a garment as a PNG, so the demo shops have product
 * pictures that are nobody's. Coordinates are on a 100 by 100 grid.
 */
function draw_garment(string $file, string $kind, string $hex): void
{
    $shapes = match ($kind) {
        'tee' => [[36, 20, 64, 20, 86, 34, 77, 49, 69, 44, 69, 82, 31, 82, 31, 44, 23, 49, 14, 34]],
        'hoodie' => [
            [36, 24, 64, 24, 80, 34, 90, 72, 79, 75, 70, 48, 70, 84, 30, 84, 30, 48, 21, 75, 10, 72, 20, 34],
            [36, 24, 41, 11, 59, 11, 64, 24, 50, 35],
        ],
        'trousers' => [[33, 14, 67, 14, 74, 88, 55, 88, 50, 40, 45, 88, 26, 88]],
        'tote' => [[24, 40, 76, 40, 80, 88, 20, 88]],
    };
    $large = 1600;
    $size = 800;
    $canvas = imagecreatetruecolor($large, $large);
    imagefill($canvas, 0, 0, imagecolorallocate($canvas, 243, 241, 236));
    [$red, $green, $blue] = array_map('hexdec', str_split($hex, 2));
    $cloth = imagecolorallocate($canvas, $red, $green, $blue);
    $seam = imagecolorallocate($canvas, intdiv($red * 3, 4), intdiv($green * 3, 4), intdiv($blue * 3, 4));
    imagesetthickness($canvas, 14);
    if ($kind === 'tote') {
        imagearc($canvas, 800, 640, 420, 760, 180, 360, $seam);
    }
    foreach ($shapes as $shape) {
        $points = array_map(static fn (int $at): int => intdiv($at * $large, 100), $shape);
        imagefilledpolygon($canvas, $points, $cloth);
        imagepolygon($canvas, $points, $seam);
    }
    if ($kind === 'tee') {
        imagefilledellipse($canvas, 800, 320, 300, 150, imagecolorallocate($canvas, 243, 241, 236));
        imagearc($canvas, 800, 320, 300, 150, 0, 180, $seam);
    }
    $picture = imagescale($canvas, $size, $size, IMG_BICUBIC);
    imagepng($picture, $file);
}
