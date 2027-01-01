import React from "react";
import { Card, CardContent, CardFooter, CardHeader } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { CourseStatsSkeleton } from "./CourseStatsPanel";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";

const CourseDetailsSkeleton: React.FC = () => (
  <Card className="gap-0 overflow-hidden border-border/50 bg-card/40 py-0 shadow-sm backdrop-blur-sm sm:gap-0 sm:py-0">
    <CardHeader className="gap-3 border-b border-border/40 pt-5 sm:pt-6">
      <Skeleton className="h-6 w-4/5 sm:h-7.5 sm:w-1/2" />
      <div className="flex items-center gap-3">
        <Skeleton className="h-6.5 w-24 rounded-md" />
        <Skeleton className="h-4 w-32" />
      </div>
      {/* The description is collapsed behind a toggle on mobile */}
      <Skeleton className="my-1 h-5 w-36 sm:hidden" />
      <div className="hidden max-w-3xl flex-col gap-1.5 py-0.5 sm:flex">
        <Skeleton className="h-4 w-full" />
        <Skeleton className="h-4 w-full" />
        <Skeleton className="h-4 w-3/5" />
      </div>
      <div className="flex flex-wrap gap-2">
        <Skeleton className="h-6.5 w-24 rounded-md" />
        <Skeleton className="h-6.5 w-36 rounded-md" />
      </div>
    </CardHeader>
    <CardContent className="space-y-5 py-5 sm:space-y-6 sm:py-6">
      <CourseStatsSkeleton />

      {/* Batch Watch Block */}
      <div className="flex flex-col justify-between gap-4 rounded-xl border border-border/50 bg-muted/20 p-4 sm:flex-row sm:items-center sm:p-5">
        <div className="flex flex-col gap-1">
          <Skeleton className="h-5 w-40" />
          <Skeleton className="h-5 w-64 max-w-full" />
        </div>
        <Skeleton className="h-11 w-full rounded-lg sm:h-10 sm:w-36" />
      </div>

      {/* History Range Selector */}
      <div className="flex items-center justify-between gap-3 border-t border-border/40 pt-5 sm:pt-6">
        <Skeleton className="h-4 w-32" />
        <Skeleton className="h-11 w-[140px] rounded-lg sm:h-9" />
      </div>

      {/* Section Blocks — single shared table layout to match real UI */}
      <div className="space-y-6 sm:space-y-8">
        {[1, 2].map((blockIndex) => (
          <div
            key={`skeleton-block-${blockIndex}`}
            className="flex flex-col gap-3 border-border/40 not-first:border-t not-first:pt-6 sm:gap-4 sm:not-first:pt-8"
          >
            <div className="flex items-center gap-2.5">
              <Skeleton className="h-6 w-28 sm:h-7" />
              <Skeleton className="h-5 w-8 rounded-md" />
            </div>

            {/* Desktop Table */}
            <div className="hidden md:block overflow-hidden rounded-xl border border-border/50">
              <Table>
                <TableHeader>
                  <TableRow className="border-border/50 bg-muted/30 hover:bg-muted/30">
                    <TableHead className="h-10 w-[45%] pl-5">
                      <Skeleton className="h-3.5 w-16 rounded" />
                    </TableHead>
                    <TableHead className="h-10 w-[30%]">
                      <Skeleton className="h-3.5 w-24 mx-auto rounded" />
                    </TableHead>
                    <TableHead className="h-10 w-[25%] pr-5">
                      <Skeleton className="h-3.5 w-12 ml-auto rounded" />
                    </TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {[1, 2, 3].map((rowIndex) => (
                    <TableRow
                      key={`skeleton-row-${blockIndex}-${rowIndex}`}
                      className="border-border/40"
                    >
                      <TableCell className="py-3.5 pl-5 font-medium">
                        <div className="flex flex-col gap-1.5">
                          <Skeleton className="h-4.5 w-8 rounded" />
                          <Skeleton className="h-4.5 w-40 rounded" />
                        </div>
                      </TableCell>
                      <TableCell className="py-3.5 text-center">
                        <Skeleton className="mx-auto h-6.5 w-24 rounded-md" />
                      </TableCell>
                      <TableCell className="py-3.5 pr-5 text-right">
                        <div className="flex items-center justify-end gap-1.5">
                          <Skeleton className="size-9 rounded-lg" />
                          <Skeleton className="size-9 rounded-lg" />
                        </div>
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </div>

            {/* Mobile Cards */}
            <div className="md:hidden">
              <div className="grid grid-cols-1 gap-3">
                {[1, 2, 3].map((cardIndex) => (
                  <div
                    key={`skeleton-card-${blockIndex}-${cardIndex}`}
                    className="border rounded-xl overflow-hidden bg-card/40 backdrop-blur-sm border-border/50 shadow-sm p-4 flex flex-col gap-3"
                  >
                    <div className="flex items-start justify-between">
                      <div className="flex flex-col gap-1">
                        <Skeleton className="h-6 w-12" />
                        <Skeleton className="h-4.5 w-24" />
                      </div>
                      <Skeleton className="h-6.5 w-24 rounded-md" />
                    </div>
                    <Skeleton className="h-5 w-3/5" />
                    <div className="flex items-center gap-2">
                      <Skeleton className="h-11 flex-1 rounded-lg" />
                      <Skeleton className="size-11 rounded-lg" />
                    </div>
                  </div>
                ))}
              </div>
            </div>
          </div>
        ))}
      </div>
    </CardContent>
    <CardFooter className="border-t border-border/40 bg-muted/20 py-4">
      <div className="flex w-full gap-3">
        <Skeleton className="mt-0.5 size-4 shrink-0 rounded" />
        <div className="flex flex-1 flex-col gap-1.5 py-0.5">
          <Skeleton className="h-4 w-full" />
          <Skeleton className="h-4 w-3/5" />
        </div>
      </div>
    </CardFooter>
  </Card>
);

export default CourseDetailsSkeleton;
