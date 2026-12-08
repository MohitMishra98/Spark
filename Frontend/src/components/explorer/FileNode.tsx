import React, { useState } from "react";
import {
  ChevronDown,
  ChevronRight,
  FileCode2,
  FileText,
  Folder,
  FolderOpen,
} from "lucide-react";
import { FileNode as FileNodeType } from "../../types/chat";

interface FileNodeProps {
  node: FileNodeType;
  depth: number;
  selectedPath: string | null;
  onSelectFile: (path: string) => void;
}

function isCodeFile(name: string): boolean {
  return /\.(ts|tsx|js|jsx|py|json|yml|yaml|toml|css|html|sh|sql|rs|go)$/i.test(
    name
  );
}

export const FileNode: React.FC<FileNodeProps> = ({
  node,
  depth,
  selectedPath,
  onSelectFile,
}) => {
  const [expanded, setExpanded] = useState(depth < 2);
  const isDirectory = node.type === "directory";
  const isSelected = !isDirectory && selectedPath === node.path;

  const handleClick = () => {
    if (isDirectory) {
      setExpanded((prev) => !prev);
    } else {
      onSelectFile(node.path);
    }
  };

  return (
    <div>
      <button
        type="button"
        onClick={handleClick}
        style={{ paddingLeft: `${8 + depth * 12}px` }}
        className={`w-full pr-2 py-1 flex items-center gap-1.5 text-left text-xs rounded transition-colors ${
          isSelected
            ? "bg-blue-600/20 text-blue-200 border-l-2 border-blue-400"
            : "text-zinc-300 hover:bg-[#121926] hover:text-white"
        }`}
        title={node.path}
      >
        {isDirectory ? (
          <>
            {expanded ? (
              <ChevronDown className="w-3 h-3 text-zinc-500 shrink-0" />
            ) : (
              <ChevronRight className="w-3 h-3 text-zinc-500 shrink-0" />
            )}
            {expanded ? (
              <FolderOpen className="w-3.5 h-3.5 text-blue-400 shrink-0" />
            ) : (
              <Folder className="w-3.5 h-3.5 text-blue-400/80 shrink-0" />
            )}
          </>
        ) : (
          <>
            <span className="w-3 shrink-0" />
            {isCodeFile(node.name) ? (
              <FileCode2 className="w-3.5 h-3.5 text-emerald-400/80 shrink-0" />
            ) : (
              <FileText className="w-3.5 h-3.5 text-zinc-400 shrink-0" />
            )}
          </>
        )}
        <span className="truncate font-mono text-[11px]">{node.name}</span>
      </button>

      {isDirectory && expanded && node.children && node.children.length > 0 && (
        <div>
          {node.children.map((child) => (
            <FileNode
              key={child.path}
              node={child}
              depth={depth + 1}
              selectedPath={selectedPath}
              onSelectFile={onSelectFile}
            />
          ))}
        </div>
      )}
    </div>
  );
};
